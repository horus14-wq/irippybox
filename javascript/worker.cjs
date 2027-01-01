// The control socket (a named pipe on Windows) carries no console output.
// Both inspector sessions are in-process, with no listening debug port.
async function serve() {
  const { Session } = require('node:inspector/promises')
  const { Worker } = require('node:worker_threads')
  const { randomUUID } = require('node:crypto')
  const { existsSync } = require('node:fs')
  const { createConnection, Socket } = require('node:net')
  const { createInterface } = require('node:readline')
  const { inspect } = require('node:util')
  const control = process.platform === 'win32'
    ? createConnection(process.env.IRIPPYBOX_NODE_PIPE)
    : new Socket({ fd: Number(process.env.IRIPPYBOX_FD) })
  delete process.env.IRIPPYBOX_FD
  delete process.env.IRIPPYBOX_NODE_PIPE
  const flag = process.env.IRIPPYBOX_INTERRUPT
  const lines = createInterface({ input: control })[Symbol.asyncIterator]()
  const send = value => control.write(JSON.stringify(value) + '\n')
  const vm = new Session()
  vm.connect()
  globalThis.importModule = (specifier, options) => import(specifier, options)
  const initial = new Set(Object.getOwnPropertyNames(globalThis))
  let prepare

  // An infinite loop blocks the main event loop. A separate thread can
  // still ask V8 to unwind it. Wait for disarm before accepting another
  // cell so a late termination can never strike the next evaluation.
  const claimed = new Int32Array(new SharedArrayBuffer(4))
  function monitor() {
    const { parentPort, workerData } = require('node:worker_threads')
    const { flag, claimed } = workerData
    const { Session } = require('node:inspector/promises')
    const { existsSync } = require('node:fs')
    const session = new Session()
    session.connectToMainThread()
    let polling, timer, stopping
    parentPort.on('message', async active => {
      if (active) {
        polling = setInterval(() => {
          if (!existsSync(flag)) return
          clearInterval(polling)
          parentPort.postMessage('abort')
          // Terminating inside an abort listener or its cleanup can leave
          // Runtime.evaluate pending forever. Only one thread may go first.
          timer = setTimeout(() => {
            if (Atomics.exchange(claimed, 0, 1) === 0) {
              stopping = session.post('Runtime.terminateExecution')
                .then(() => parentPort.postMessage('terminated'))
            }
          }, 75)
        }, 20)
      } else {
        clearInterval(polling)
        clearTimeout(timer)
        await stopping
        stopping = undefined
        parentPort.postMessage('idle')
      }
    })
  }
  const watchdog = new Worker('(' + monitor.toString() + ')()', {
    eval: true, workerData: { flag, claimed }, execArgv: []
  })
  let controller, stopped
  watchdog.on('message', event => {
    if (event === 'idle') return stopped()
    // A blocked event loop handles the signal after V8 has unwound the loop.
    if (event === 'terminated' || Atomics.exchange(claimed, 0, 1) === 0) controller.abort()
  })

  async function names() {
    const lexical = (await vm.post('Runtime.globalLexicalScopeNames')).names
    const added = Object.getOwnPropertyNames(globalThis).filter(name => !initial.has(name) && name !== 'irippyboxSignal')
    return [...new Set([...lexical, ...added])]
  }

  async function evaluate(expression) {
    const { result, exceptionDetails } = await vm.post('Runtime.evaluate', {
      expression, replMode: true, awaitPromise: true, objectGroup: 'cell'
    })
    if (exceptionDetails) {
      const error = exceptionDetails.exception
      throw Error(error?.description ?? error?.value ?? exceptionDetails.text)
    }
    if (!result.objectId) {
      if (result.type === 'undefined') return ''
      return result.unserializableValue ?? inspect(result.value, { maxStringLength: 8000 })
    }
    // Pass the live object back to this context without JSON serialization.
    const key = randomUUID()
    let value
    try {
      globalThis[key] = object => { value = object }
      await vm.post('Runtime.callFunctionOn', {
        objectId: result.objectId, arguments: [{value: key}],
        functionDeclaration: 'function(key) { globalThis[key](this) }'
      })
      return inspect(value, {
        customInspect: false, depth: 3, maxArrayLength: 32, maxStringLength: 8000
      })
    } finally {
      delete globalThis[key]
    }
  }

  for await (const line of lines) {
    const request = JSON.parse(line)
    send({ rpc: { op: 'cell_ready' } })
    const ready = await lines.next()
    if (ready.done) break
    if (!JSON.parse(ready.value).proceed) {
      send({ ok: false, text: 'Interrupted', error_code: 'interrupted', interrupted: true })
      continue
    }
    let ok = true, text, prepared
    controller = new AbortController()
    globalThis.irippyboxSignal = controller.signal
    try {
      let code = request.code
      if (request.op !== 'execute') {
        const bindings = await names()
        if (request.name === undefined) text = bindings.sort().join('\n')
        else if (bindings.includes(request.name) && /^[$_\p{ID_Start}][$\u200C\u200D\p{ID_Continue}]*$/u.test(request.name)) {
          code = request.name
        } else throw Error('Unknown binding')
      } else if (['ts', 'typescript'].includes(request.language)) {
        prepare ??= createTypeChecker()
        prepared = prepare(code, await names())
        code = prepared.javascript
      }
      if (code !== undefined && !existsSync(flag)) {
        Atomics.store(claimed, 0, 0)
        watchdog.postMessage(true)
        try {
          text = await evaluate(code)
        } finally {
          await new Promise(resolve => { stopped = resolve; watchdog.postMessage(false) })
        }
      }
    } catch (error) {
      ok = false
      text = String(error.message ?? error)
    } finally {
      await vm.post('Runtime.releaseObjectGroup', { objectGroup: 'cell' })
    }
    if (controller.signal.aborted || existsSync(flag)) {
      send({ ok: false, text: 'Interrupted', error_code: 'interrupted', interrupted: true })
      continue
    }
    if (ok) prepared?.commit()
    const truncated = text.length > 24000
    if (truncated) text = text.slice(0, 16000) + '\n[…truncated…]\n' + text.slice(-8000)
    send({ ok, text: text.toWellFormed(), truncated, error_code: ok ? undefined : 'cell_error' })
  }
  await watchdog.terminate()
}

serve().catch(error => { console.error(error); process.exit(1) })

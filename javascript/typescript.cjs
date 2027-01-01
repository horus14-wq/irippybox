// A virtual module keeps declarations and control flow from successful
// cells for type checking. Only the new cell is compiled for execution.
function createTypeChecker() {
  const path = require('node:path')
  const cwd = process.cwd()
  const configured = process.env.IRIPPYBOX_TYPESCRIPT
  if (configured && !path.isAbsolute(configured)) {
    throw Error('IRIPPYBOX_TYPESCRIPT must be an absolute path to the TypeScript compiler API')
  }
  let ts
  try {
    ts = require(configured || 'typescript')
  } catch (error) {
    throw Error('Checked TypeScript needs the compiler API. Install typescript@6 in the workspace or set IRIPPYBOX_TYPESCRIPT. ' + error.message.split('\n')[0])
  }
  if (typeof ts.createLanguageService !== 'function') {
    throw Error('This TypeScript package has no compiler API. Use typescript@6.')
  }
  const file = path.join(cwd, '__irippybox__.ts')
  const globals = path.join(cwd, '__irippybox__.d.ts')
  // TypeScript can ask for the same Windows file with forward slashes
  // or a different drive-letter case. Match both virtual files by path.
  function canonical(name) {
    const absolute = path.resolve(cwd, name)
    return ts.sys.useCaseSensitiveFileNames ? absolute : absolute.toLowerCase()
  }
  const sourceKey = canonical(file)
  const globalsKey = canonical(globals)
  const options = {
    target: ts.ScriptTarget.ES2022,
    module: ts.ModuleKind.ESNext,
    moduleResolution: ts.ModuleResolutionKind.Bundler,
    strict: true, skipLibCheck: true, noEmit: true,
    types: []
  }
  const node = ts.resolveTypeReferenceDirective('node', file, options, ts.sys).resolvedTypeReferenceDirective
  if (node) options.types.push('node')
  let history = 'export {};\n'
  let source, declarations, version = 0
  const service = ts.createLanguageService({
    ...ts.sys,
    useCaseSensitiveFileNames: () => ts.sys.useCaseSensitiveFileNames,
    getCurrentDirectory: () => cwd,
    getScriptFileNames: () => [file, globals],
    getScriptVersion(name) {
      const key = canonical(name)
      return key === sourceKey || key === globalsKey ? String(version) : '0'
    },
    getScriptSnapshot(name) {
      const key = canonical(name)
      const text = key === sourceKey ? source : key === globalsKey ? declarations : ts.sys.readFile(name)
      if (text !== undefined) return ts.ScriptSnapshot.fromString(text)
    },
    getCompilationSettings: () => options,
    getDefaultLibFileName: ts.getDefaultLibFilePath
  })

  // Runtime.evaluate has no dynamic import callback. Preserve import()
  // for type checking and route it through Node's loader at runtime.
  function dynamicImports(context) {
    function visit(node) {
      if (node.kind === ts.SyntaxKind.ImportKeyword) {
        return context.factory.createPropertyAccessExpression(
          context.factory.createIdentifier('globalThis'), 'importModule')
      }
      return ts.visitEachChild(node, visit, context)
    }
    return visit
  }

  return function prepare(code, names) {
    // JS bindings have no declared type. Ambient declarations let cells
    // refer to them without overriding typed bindings in the virtual module.
    declarations = 'declare function importModule(name: string): Promise<any>;\n' +
      'declare const irippyboxSignal: AbortSignal;\n'
    if (!node) declarations += 'declare function require(name: string): any;\n'
    for (const name of names) {
      if (ts.isIdentifierText(name, options.target)) declarations += 'declare var ' + name + ': any;\n'
    }
    source = history + code + '\n;\n'
    version++
    const diagnostics = [
      ...service.getSyntacticDiagnostics(file),
      ...service.getSemanticDiagnostics(file)
    ].filter(d => d.start === undefined || d.start >= history.length)
    if (diagnostics.length) {
      const messages = diagnostics.slice(0, 10).map(d => {
        const offset = Math.max((d.start ?? history.length) - history.length, 0)
        const line = code.slice(0, offset).split('\n')
        return 'TS' + d.code + ' at ' + line.length + ':' + (line.at(-1).length + 1) +
          ' ' + ts.flattenDiagnosticMessageText(d.messageText, '\n')
      })
      throw Error(messages.join('\n'))
    }
    const tree = service.getProgram().getSourceFile(file)
    for (const stmt of tree.statements) {
      if (stmt.getStart(tree) < history.length) continue
      if (ts.isImportDeclaration(stmt) || ts.isImportEqualsDeclaration(stmt) ||
          ts.isExportDeclaration(stmt) || ts.isExportAssignment(stmt) ||
          stmt.modifiers?.some(m => m.kind === ts.SyntaxKind.ExportKeyword)) {
        throw Error('Use require() or await importModule() in a cell instead of static imports or exports.')
      }
    }
    const javascript = ts.transpileModule(code, {
      compilerOptions: {
        target: options.target, module: options.module,
        alwaysStrict: false, moduleDetection: ts.ModuleDetectionKind.Legacy
      },
      transformers: { before: [dynamicImports] }
    }).outputText
    return {
      javascript,
      commit() { history = source }
    }
  }
}

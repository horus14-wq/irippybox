"""Optional Jupyter backends, embedded alongside worker.py."""


class JupyterWorker:
    def __init__(self, channel, language):
        self.channel = channel
        self.language = language
        self.client = None
        self.flag = os.environ["IRIPPYBOX_INTERRUPT"]

    def start(self):
        import subprocess
        import tempfile
        from string import Template
        try:
            from jupyter_client import BlockingKernelClient
            from jupyter_client.kernelspec import KernelSpecManager
        except ImportError as exc:
            raise RuntimeError(f"Install jupyter-client in {sys.executable} and register a {self.language} kernel") from exc

        manager = KernelSpecManager()
        requested = os.getenv(f"IRIPPYBOX_{self.language.upper()}_KERNEL")
        matches = [name for name, spec in manager.get_all_specs().items()
                   if spec["spec"].get("language", "").lower() == self.language]
        if requested:
            matches = [name for name in matches if name == requested]
        elif self.language in matches:
            matches = [self.language]
        if len(matches) != 1:
            raise RuntimeError(
                f"Expected one {self.language} kernel, found {matches}. Check jupyter kernelspec list "
                f"and IRIPPYBOX_{self.language.upper()}_KERNEL")
        spec = manager.get_kernel_spec(matches[0])
        env = os.environ.copy()
        env.update({key: Template(value).safe_substitute(env) for key, value in spec.env.items()})
        if self.language == "mojo":
            # The server engine in mojokernel 26.1 can lose bindings between cells.
            env.setdefault("MOJO_KERNEL_ENGINE", "pexpect")
            env.setdefault("MOJO_KERNEL_LSP", "0")
        env["IRIPPYBOX_INTERRUPT"] = self.flag
        self.interrupt_mode = spec.interrupt_mode
        with tempfile.TemporaryDirectory(dir=os.path.dirname(self.flag)) as folder:
            path = os.path.join(folder, "connection.json")
            client = BlockingKernelClient(connection_file=path, ip="127.0.0.1")
            client.write_connection_file()
            args = [part.replace("{connection_file}", path).replace("{resource_dir}", spec.resource_dir)
                    .replace("{prefix}", sys.prefix) for part in spec.argv]
            if args[0] in ("python", "python3", f"python3.{sys.version_info.minor}"):
                args[0] = sys.executable
            # Keep the subprocess in the adapter group. Jupyter's normal launcher
            # starts another session which would survive reset or forced stop.
            proc = self.proc = subprocess.Popen(args, env=env, stdin=subprocess.DEVNULL)

            def watch():
                # No restart or replay. Wake Rust even during a blocking request.
                proc.wait()
                os._exit(1)

            threading.Thread(target=watch, daemon=True).start()
            try:
                # Heartbeats can time out during Julia package compilation.
                # The process watcher handles actual exits.
                client.start_channels(hb=False, stdin=False)
                client.wait_for_ready(timeout=120)
                self.channel.rpc("kernel_ready")
                self.client = client
            except Exception as exc:
                print(f"{self.language} kernel failed to start: {exc}", file=sys.stderr)
                os._exit(1)

    def dispatch(self, request):
        if request["op"] == "execute":
            code = request["code"]
        elif request.get("name") is None and self.language in ("julia", "rust"):
            code = ":vars" if self.language == "rust" else "names(Main)"
        else:
            return reply(False, f"Use a {self.language} cell to display the value.")
        if self.client is None:
            self.start()
        output = Capture(OUTPUT_HEAD, OUTPUT_TAIL)

        def collect(message):
            kind, content = message["msg_type"], message["content"]
            if kind == "stream":
                output.write(content["text"])
            elif kind in ("execute_result", "display_data", "update_display_data"):
                output.write(content["data"].get("text/plain", "[non-text result]") + "\n")
            elif kind == "error":
                trace = "\n".join(content.get("traceback", [])) or content.get("evalue", "")
                output.write(re.sub(r"\x1b\[[0-9;]*m", "", trace))

        if os.path.exists(self.flag):
            return reply(False, "Interrupted before execution", interrupted=True)
        try:
            result, interrupted, sent = self.execute(code, request["op"] == "execute", collect)
        except Exception as exc:
            # Reusing an undrained channel might overlap two cells. The
            # supervisor reports the loss and never replays the input.
            print(f"{self.language} kernel communication failed: {exc}", file=sys.stderr)
            os._exit(1)
        text = output.getvalue().rstrip("\n").replace("[Python output truncated:", "[Kernel output truncated:")
        if self.language == "mojo" and result.get("ename") in ("REPLError", "TimeoutError"):
            # A disconnected REPL or a prompt timeout is not a clean idle
            # boundary. An expression might still be running underneath it.
            print(text or result.get("evalue"), file=sys.stderr)
            os._exit(1)
        if interrupted:
            if sent and self.language == "rust":
                # Evcxr interrupts by replacing the process which stores
                # values. Its compiler and definitions live in the kernel.
                return reply(False, "Interrupted. Evcxr can discard live variables on interrupt. "
                             "Check :vars before continuing. Item definitions remain available.",
                             interrupted=True, state_lost=True)
            return reply(False, "Interrupted", interrupted=True)
        return reply(result["status"] == "ok", text or result.get("evalue", ""), truncated=output.truncated)

    def execute(self, code, history, collect):
        """Handle cancellation on the same thread as all ZeroMQ operations.

        Never unwind out of a blocking execute on interruption. Drain the
        matching shell reply and IOPub idle, in either order, before reuse.
        """
        import zmq
        client = self.client
        shell, output, control = client.shell_channel, client.iopub_channel, client.control_channel
        poller = zmq.Poller()
        channels = {channel.socket: channel for channel in (shell, output, control)}
        for socket in channels:
            poller.register(socket, zmq.POLLIN)
        msg_id = client.execute(code, allow_stdin=False, store_history=history)
        result = interrupted_at = control_id = None
        busy = idle = sent = False
        while not idle or result is None or control_id is not None:
            for socket, _ in poller.poll(40):
                channel = channels[socket]
                message = channel.get_msg()
                kind = message["msg_type"]
                parent = message["parent_header"].get("msg_id")
                if channel is control:
                    if kind == "interrupt_reply" and parent == control_id:
                        control_id = None
                    continue
                if parent != msg_id:
                    continue
                if channel is shell:
                    if kind == "execute_reply":
                        result = message["content"]
                elif kind == "status":
                    state = message["content"]["execution_state"]
                    busy |= state == "busy"
                    idle |= state == "idle"
                else:
                    collect(message)

            if interrupted_at is None and os.path.exists(self.flag):
                interrupted_at = time.monotonic()
            if interrupted_at is None or sent or idle or result is not None or not busy:
                continue
            if self.language == "mojo":
                # In the pexpect backend Ctrl-C kills the live REPL. A loop
                # can observe the flag. Rust enforces the outer deadline.
                continue
            if self.language == "rust" and time.monotonic() - interrupted_at < 2:
                # Let cooperative loops return without losing their values.
                continue
            if self.interrupt_mode == "message" or WINDOWS:
                request = client.session.msg("interrupt_request")
                control_id = request["header"]["msg_id"]
                control.send(request)
            else:
                self.proc.send_signal(signal.SIGINT)
            sent = True
        return result, interrupted_at is not None, sent

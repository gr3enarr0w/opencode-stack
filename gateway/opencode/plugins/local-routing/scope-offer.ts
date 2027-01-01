export const INTERACTIVE_SCOPE_MARKER = "OPENCODE_STACK_INTERACTIVE_SCOPE"
export const INTERACTIVE_SCOPE_NATIVE_VALUE = "standalone-native"

const VALUE_FLAGS = new Set([
  "--prompt", "-p", "--model", "-m", "--agent", "--title", "--session", "-s",
  "--config", "--log-level", "--port", "--hostname", "--variant", "--cwd", "--directory",
])

function cliArguments(argv: readonly string[]) {
  const first = argv[1]
  if (!first || first.startsWith("-") || first === "run" || first === "mini"
      || first === "serve" || first === "attach" || first === "web" || first === "acp") {
    return argv.slice(1)
  }
  return argv.slice(2)
}

function commandArguments(args: readonly string[]) {
  for (let index = 0; index < args.length; index++) {
    const token = args[index]
    if (!token) continue
    if (token === "--") return { command: undefined, rest: [] }
    if (token.startsWith("-")) {
      const name = token.split("=", 1)[0]
      if (VALUE_FLAGS.has(name) && !token.includes("=")) index++
      continue
    }
    return { command: token, rest: args.slice(index + 1) }
  }
  return { command: undefined, rest: [] }
}

export function isStandaloneServeProcess(argv: readonly string[]) {
  const { command, rest } = commandArguments(cliArguments(argv))
  return command === "serve" && rest.includes("--stdio") && !rest.includes("--service")
}

function isManagedServeProcess(argv: readonly string[], env: Record<string, string | undefined>) {
  const { command, rest } = commandArguments(cliArguments(argv))
  const port = env.OPENCODE_STACK_PRIVATE_SERVER_PORT
  const password = env.OPENCODE_PASSWORD
  return command === "serve" && rest.length === 4
    && rest[0] === "--hostname" && rest[1] === "127.0.0.1"
    && rest[2] === "--port" && rest[3] === port
    && typeof port === "string" && /^[0-9]{1,5}$/.test(port)
    && Number(port) > 0 && Number(port) <= 65535
    && typeof password === "string" && /^[A-Za-z0-9_-]{32}$/.test(password)
}

export function nativeBehaviorSelected(options: {
  argv?: readonly string[]
  env?: Record<string, string | undefined>
} = {}) {
  const argv = options.argv ?? process.argv
  const env = options.env ?? process.env
  // The stack CLI marks an explicit terminal opt-out. Honor it only in the
  // isolated standalone stdio or authenticated managed loopback server.
  // Absent or unknown flags preserve the prior scoped Auto behavior.
  return env[INTERACTIVE_SCOPE_MARKER] === INTERACTIVE_SCOPE_NATIVE_VALUE
    && (isStandaloneServeProcess(argv) || isManagedServeProcess(argv, env))
}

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

export function nativeBehaviorSelected(options: {
  argv?: readonly string[]
  env?: Record<string, string | undefined>
} = {}) {
  const argv = options.argv ?? process.argv
  const env = options.env ?? process.env
  // The stack CLI marks an explicit terminal opt-out. Honor it only in the
  // isolated standalone stdio serve process, never in a shared service process.
  // Absent or unknown flags preserve the prior scoped Auto behavior.
  return env[INTERACTIVE_SCOPE_MARKER] === INTERACTIVE_SCOPE_NATIVE_VALUE
    && isStandaloneServeProcess(argv)
}

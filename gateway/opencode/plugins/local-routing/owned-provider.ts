import { createHash } from "node:crypto"
import { lstatSync, realpathSync } from "node:fs"
import { createConnection } from "node:net"
import { dirname } from "node:path"

export async function admitOwnedRequest(endpoint: string | undefined, operation: string, request: Request) {
  if (!endpoint || !/^[0-9a-f]{32}$/.test(operation)) return undefined
  try {
    const parent = lstatSync(dirname(endpoint))
    const status = lstatSync(endpoint)
    const uid = process.geteuid()
    if (realpathSync(dirname(endpoint)) !== dirname(endpoint)
        || !parent.isDirectory() || parent.uid !== uid || (parent.mode & 0o077)
        || !status.isSocket() || status.uid !== uid || (status.mode & 0o077)) return undefined
    const digest = createHash("sha256")
      .update(request.method).update("\0").update(request.url).update("\0")
      .update(await request.clone().text()).digest("hex")
    const response = await new Promise<string>((accept, reject) => {
      const socket = createConnection(endpoint)
      let value = ""
      socket.setEncoding("utf8")
      socket.setTimeout(500, () => socket.destroy(new Error("Provider admission unavailable")))
      socket.on("error", reject)
      socket.on("connect", () => socket.write(
        JSON.stringify({ action: "admit", operation, request: digest }) + "\n",
      ))
      socket.on("data", chunk => {
        value += chunk
        if (value.length > 2048) socket.destroy(new Error("Invalid provider admission"))
      })
      socket.on("end", () => accept(value))
    })
    const verdict = JSON.parse(response)
    return verdict.operation === operation && verdict.request === digest && verdict.admitted === true
      ? digest : undefined
  } catch {
    return undefined
  }
}

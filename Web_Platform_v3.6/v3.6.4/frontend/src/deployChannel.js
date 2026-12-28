// Same private-channel format as WorkspaceOnce. Never send the pairing password.
const bytes = text => new TextEncoder().encode(text)
const hex = data => Array.from(data, x => x.toString(16).padStart(2, '0')).join('')

export async function connect(port, password) {
  if (!Number.isInteger(port) || port < 1024 || port > 65535 || !crypto.subtle) throw new Error()
  const base = 'http://127.0.0.1:' + port + '/deploy/'
  async function post(op, message) {
    const response = await fetch(base + op, {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(message),
      credentials: 'omit', redirect: 'error', cache: 'no-store', referrerPolicy: 'no-referrer',
      signal: AbortSignal.timeout(8000)
    })
    if (!response.ok) throw new Error()
    return response.json()
  }
  const { id } = await post('id', {})
  if (!/^[0-9a-f]{32}$/.test(id)) throw new Error()
  const seed = await crypto.subtle.importKey('raw', bytes(password), 'PBKDF2', false, ['deriveKey'])
  password = ''
  const key = await crypto.subtle.deriveKey({
    name: 'PBKDF2', salt: bytes(id), iterations: 600000, hash: 'SHA-256'
  }, seed, { name: 'AES-GCM', length: 256 }, false, ['encrypt', 'decrypt'])
  return async (op, data) => {
    const iv = crypto.getRandomValues(new Uint8Array(12))
    const encrypted = await crypto.subtle.encrypt({
      name: 'AES-GCM', iv, additionalData: bytes(op)
    }, key, bytes(JSON.stringify(data)))
    const reply = await post(op, {id, iv: hex(iv), body: btoa(String.fromCharCode(...new Uint8Array(encrypted)))})
    if (!/^[0-9a-f]{24}$/.test(reply.iv)) throw new Error()
    const decoded = await crypto.subtle.decrypt({
      name: 'AES-GCM', iv: Uint8Array.from(reply.iv.match(/../g), x => parseInt(x, 16)),
      additionalData: bytes(op + ':reply:' + hex(iv))
    }, key, Uint8Array.from(atob(reply.body), x => x.charCodeAt(0)))
    return JSON.parse(new TextDecoder().decode(decoded))
  }
}

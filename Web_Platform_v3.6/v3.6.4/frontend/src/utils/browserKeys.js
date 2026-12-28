// Same-origin browser storage. A non-exportable CryptoKey still permits use by
// scripts on this origin, so only offer persistence on the local desktop.
export function canRememberKeys() {
  try {
    return ['127.0.0.1', 'localhost', '[::1]'].includes(location.hostname) &&
      window.isSecureContext && !!window.indexedDB && !!crypto.subtle && !!crypto.randomUUID
  } catch { return false }
}

const encoder = new TextEncoder()
function scope(profile) {
  return JSON.stringify([profile.id, profile.model_mode, profile.endpoint.trim(), profile.model.trim(),
    profile.api_auth || 'bearer', profile.api_mapping ? 'mapped-json' : profile.api_protocol || 'chat-completions'])
}

export function matchingKey(profile, target) {
  if (!profile?.savedKeyId || profile.model_mode !== 'api' || target.api_key_env?.trim()) return null
  return scope(profile) === scope({ ...target, id: profile.id, endpoint: target.api_endpoint ?? target.endpoint })
    ? profile : null
}

async function storeEntry(mode, action) {
  if (!canRememberKeys()) throw new Error('当前浏览器无法使用本机密钥，请改用环境变量或临时密钥。')
  return new Promise((resolve, reject) => {
    const fail = () => reject(new Error('无法访问本机密钥库，请检查浏览器存储权限。'))
    const open = indexedDB.open('utt-browser-credentials-v1', 1)
    open.onupgradeneeded = () => open.result.createObjectStore('entries')
    open.onerror = fail
    open.onsuccess = () => {
      const db = open.result
      try {
        const tx = db.transaction('entries', mode)
        tx.onabort = fail
        const request = action(tx.objectStore('entries'))
        tx.oncomplete = () => resolve(request.result)
      } catch { fail() }
      finally { db.close() }
    }
  })
}

export async function rememberKey(profile, secret) {
  const ref = crypto.randomUUID()
  const key = await crypto.subtle.generateKey({ name: 'AES-GCM', length: 256 }, false, ['encrypt', 'decrypt'])
  const iv = crypto.getRandomValues(new Uint8Array(12))
  const data = await crypto.subtle.encrypt({ name: 'AES-GCM', iv, additionalData: encoder.encode(scope(profile)) },
    key, encoder.encode(secret))
  await storeEntry('readwrite', store => store.add({ key, iv, data }, ref))
  return ref
}

export function removeKey(ref) {
  return storeEntry('readwrite', store => store.delete(ref))
}

// Resolve only for a user-initiated operation. Do not populate a form or profile with decrypted data.
export async function useSavedKey(profile, request) {
  if (!profile || request.api_key || request.api_key_env?.trim()) return
  const target = matchingKey(profile, request)
  if (!target) throw new Error('接口或模型已变更，请重新指定密钥。')
  const additionalData = encoder.encode(scope(target))
  const entry = await storeEntry('readonly', store => store.get(target.savedKeyId))
  try {
    const bytes = await crypto.subtle.decrypt({ name: 'AES-GCM', iv: entry.iv, additionalData }, entry.key, entry.data)
    request.api_key = new TextDecoder().decode(bytes)
  } catch {
    throw new Error('本机密钥不可用，请编辑档案重新保存密钥或使用环境变量。')
  }
}

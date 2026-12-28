<template>
  <section class="card" aria-label="云端连接档案">
    <div class="card-header">
      <h3 class="card-title">云端连接档案</h3>
      <span class="pill" data-testid="account-state">{{ state?.verified
        ? (state.simulated ? '离线模拟 · ' : '已核验 · ') + state.subject_hint : '身份未核实 · 只读' }}</span>
    </div>
    <div class="card-body" v-if="state">
      <p class="muted small">只填写服务端凭据别名。请勿输入密钥。更换账号前请在原账号完成任务并核实关机。</p>
      <div v-for="(p, id) in state.profiles" :key="id" class="connection">
        <strong>{{ p.name }}</strong>
        <span>{{ p.platform }} · {{ p.tenant }} · {{ p.alias }}</span>
        <span v-if="state.active === id" class="pill">当前档案</span>
        <button v-if="p.platform === 'aup' && state.platforms[p.platform]?.identity === 'unverified'" class="btn btn-sm" :disabled="busy || loading" @click="directory.choose(id); directory.$el.scrollIntoView({block:'center'})">选为只读档案</button>
        <button v-else class="btn btn-sm" :disabled="busy || loading" @click="change('verify',id)">核验并切换</button>
        <button v-if="state.active === id" class="btn btn-sm" :disabled="busy || loading" @click="change('disconnect',id)">断开档案</button>
        <button v-else class="btn btn-sm" :disabled="busy || loading" @click="change('delete',id)">删除档案</button>
      </div>
      <form class="connection" @submit.prevent="change('add',form)">
        <label>名称<input v-model.trim="form.name" required maxlength="48" /></label>
        <label>平台<select v-model="form.platform"><option v-for="(_,key) in state.platforms" :key="key">{{ key }}</option></select></label>
        <label>租户<input v-model.trim="form.tenant" required maxlength="48" /></label>
        <label>凭据别名<input v-model.trim="form.alias" required pattern="[A-Z][A-Z0-9_]{0,39}" autocomplete="off" /></label>
        <button class="btn btn-primary btn-sm" :disabled="busy || loading">添加档案</button>
      </form>
      <p class="muted small" v-if="state.platforms[form.platform]?.identity === 'unverified'">
        该平台的稳定账号标识尚未核实。可保存档案，暂不开放资源操作。
      </p>
      <AupDirectory ref="directory" :profiles="state.profiles" :revision="state.revision" :disabled="busy || loading" />
      <details v-if="state.legacy.length">
        <summary>历史任务（只读） · {{ state.legacy.length }}</summary>
        <p v-for="item in state.legacy" :key="item.digest">{{ item.id }} · {{ item.status }} · {{ item.linked ? '已核对归属' : '归属未核实' }}</p>
      </details>
    </div>
    <p v-if="error" role="alert" class="alert alert-error">{{ error }}</p>
    <ReviewFiles />
  </section>
</template>
<script setup>
import { ref, onMounted } from 'vue'
import ReviewFiles from './ReviewFiles.vue'
import AupDirectory from './AupDirectory.vue'
import { api } from '../api'
defineProps({ loading: Boolean })
const directory = ref(null)
const state = ref(null)
const busy = ref(false)
const error = ref('')
const form = ref({ name: '', platform: 'aup', tenant: '', alias: 'DEFAULT' })
onMounted(async () => {
  try { state.value = await api.accounts() } catch (e) { error.value = e.message }
})
async function change(action, body) {
  if (busy.value) return
  if (action === 'delete' && !window.confirm('仅删除连接档案，历史记录和云端资源将保留。继续吗？')) return
  busy.value = true
  error.value = ''
  try {
    await api.changeAccount(action, body, state.value.revision)
    window.location.reload()
  } catch (e) {
    error.value = e.message
    busy.value = false
  }
}
</script>
<style scoped>
.connection { display:flex; align-items:end; flex-wrap:wrap; gap:12px; margin:14px 0; overflow-wrap:anywhere }
.connection label { display:grid; gap:4px; font-size:13px; max-width:100% }
.connection input, .connection select { min-width:0; width:100% }
</style>

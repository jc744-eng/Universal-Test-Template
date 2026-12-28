<template>
 <section class="cloud-library" aria-label="云端文件管理" data-testid="cloud-models">
  <div class="v4-actions">
   <button class="files-toggle" type="button" :aria-expanded="expanded" aria-controls="aup-files" @click="expanded=!expanded">
    <span aria-hidden="true">{{expanded?'▾':'▸'}}</span> 管理云端文件<span v-if="catalog">（{{catalog.models.length}} 个版本）</span>
   </button>
   <span class="spacer"></span>
   <button type="button" class="btn btn-sm" :disabled="busy||!!preview" @click="$emit('scan')"><UiIcon name="refresh"/> 刷新列表</button>
  </div>
  <p v-if="status" role="status">{{status}}</p>
  <p v-if="issue" role="alert" class="bad">{{issue}}</p>
  <p v-else-if="!catalog && !status" class="muted" role="status">正在等待读取工作区文件…</p>
  <p v-else-if="unidentified && !expanded" class="warn">有未识别的旧缓存，可展开「管理云端文件」匹配。</p>
  <div v-show="expanded" id="aup-files">
  <div class="library-help">仅显示当前工作区的文件。删除前会列出文件数量和可释放空间。</div>
  <p v-if="catalog && !catalog.models.length" class="muted" role="status">尚未发现权重文件。请在下方填写模型 ID。</p>
  <template v-else-if="catalog">
  <div class="versions">
   <article v-for="entry in catalog.models" :key="entry.key" class="version" :data-origin="entry.source">
    <div class="version-info">
     <strong>{{entry.repo||entry.match?.repo||'旧版缓存 · '+entry.location}}</strong>
     <div class="facts">
      <span class="source">{{origins[entry.source]}}</span>
      <code v-if="entry.commit||entry.match" :title="entry.commit||entry.match.commit">{{(entry.commit||entry.match.commit).slice(0,12)}}</code>
      <span v-else>未记录版本</span>
      <span v-if="entry.match" :class="entry.match.provisional?'warn':'ok'">{{entry.match.provisional?'候选 · 待核对':'已匹配缓存编号'}}</span>
      <span>{{entry.count}} 个文件 · {{size(entry.size)}}</span>
      <span v-if="!entry.layout_complete" class="warn">文件不全</span>
     </div>
     <small v-if="entry.match?.provisional">旧版编号 {{entry.location}} 与此版本相符。预检会核对完整编号。</small>
     <small v-else-if="!entry.repo&&!entry.match">现有记录无法确定名称。可选用已保存的档案或填写模型 ID 匹配。</small>
     <small v-if="!entry.owned" class="warn">当前用户没有独立管理权限，请到工作区核对文件归属和目录权限。</small>
    </div>
    <div class="version-controls">
     <button v-if="entry.source==='legacy'&&!entry.repo" type="button" class="btn btn-sm" :disabled="busy||loaded" @click="match(entry)">匹配旧缓存</button>
     <button type="button" class="btn btn-sm btn-danger" :disabled="busy||loaded||!entry.owned" @click="$emit('remove',entry)">删除云端文件</button>
    </div>
   </article>
  </div>
  </template>
  <small v-if="loaded">切换模型或删除文件前请先卸载当前模型。卸载不会关闭服务器。</small>
  <small v-if="catalog?.limited||catalog?.skipped" class="warn">只显示已识别的部分目录。权限受限、异常链接或超过扫描上限的内容会跳过。</small>
  <details>
   <summary>在 JupyterLab 哪里查看</summary>
   <p>新保留的版本放在主目录下的 <code>UTT-Models/组织名/模型名/提交号</code>。手动下载可放在 <code>models/组织名/模型名</code>，也可再加一层完整提交号。</p>
   <p>同时识别 Hugging Face Hub 快照和旧版 <code>.utt-v4-cache</code>。以点开头的目录可能隐藏。临时文件随卸载清理，停机后能否保留由工作区存储策略决定。</p>
  </details>
  </div>
 </section>
 <dialog ref="dialog" class="file-confirm" aria-labelledby="delete-title" @keydown.esc.stop @cancel.prevent="cancel">
  <template v-if="preview">
   <h3 id="delete-title">删除这个云端版本？</h3>
   <strong>{{preview.version.repo||'旧版缓存 · '+preview.version.location}}</strong>
   <p v-if="preview.version.source==='legacy'&&preview.version.repo">缓存编号 {{preview.version.location}}</p>
   <p>{{origins[preview.version.source]}} · {{preview.version.commit||'未记录版本'}}</p>
   <p>将移除 {{preview.version.count}} 个模型文件，预计释放 {{size(preview.size)}}。<template v-if="preview.shared">保留 {{preview.shared}} 个其他版本共用的文件。</template></p>
   <p class="warn">云端文件删除后无法撤销。实验、报告、浏览器档案和其他版本将保留。</p>
   <div class="version-controls">
    <button type="button" class="btn" autofocus @click="cancel">取消</button>
    <button type="button" class="btn btn-danger" :disabled="busy||loaded" @click="confirmDelete">确认删除云端文件</button>
   </div>
  </template>
 </dialog>
</template>

<script setup>
import {ref,computed,watch,nextTick,onBeforeUnmount} from 'vue'
import UiIcon from './UiIcon.vue'
import {formatBytes as size} from '../cloudDisplay'
const props=defineProps({catalog:Object,busy:Boolean,loaded:Boolean,issue:String,status:String,preview:Object})
const emit=defineEmits(['scan','match','remove','dismiss','confirm'])
const expanded=ref(false)
const unidentified=computed(()=>props.catalog?.models.some(x=>x.source==='legacy'&&!x.repo&&!x.match))
function match(entry){expanded.value=false;emit('match',entry)}
const origins={workspace:'UTT-Models',legacy:'旧版缓存',library:'手动下载',hub:'Hugging Face'}
const dialog=ref()
function cancel(){dialog.value?.close();emit('dismiss')}
function confirmDelete(){dialog.value.close();emit('confirm',props.preview)}
watch(()=>props.preview,async value=>{
 if(value){await nextTick();if(props.preview===value)dialog.value?.showModal()}
 else dialog.value?.close()
})
onBeforeUnmount(()=>dialog.value?.close())
</script>

<style scoped>
.cloud-library{flex:1 1 100%;min-width:0;border-top:1px solid #dbe5fa;padding-top:7px;font-size:13px;line-height:1.55;overflow-wrap:anywhere}
.files-toggle{border:0;background:transparent;padding:4px 0;cursor:pointer;color:#304ab7;font:inherit;font-weight:600}
.source{border-radius:6px;background:#eaf0ff;color:#354ca3;padding:2px 6px;font-size:12px}
.library-help,.facts,small,.cloud-library details p,.file-confirm p{color:#536482}
.library-help{margin:4px 0 9px}.cloud-library p{margin:7px 0}.cloud-library summary{color:#374fc1;cursor:pointer;font-size:12px;margin-top:9px}
.versions{display:grid;gap:7px;max-height:242px;overflow:auto}
.version{display:flex;align-items:center;justify-content:space-between;gap:9px;padding:11px 13px;background:white;border:1px solid #dfe6f2;border-radius:10px;flex-wrap:wrap}
.version-info{min-width:0;flex:1 1 260px}.version-info>strong{font-size:14px}
.facts,.version-controls{display:flex;align-items:center;flex-wrap:wrap;gap:5px 10px}
.facts{margin-top:5px;font-size:12px}small{display:block;margin-top:5px}.warn,.file-confirm .warn{color:#945314}.ok{color:#087961}
.file-confirm{border:1px solid #d3ddec;border-radius:16px;width:min(calc(100vw - 32px),465px);padding:22px;color:var(--text);margin:auto;box-shadow:0 14px 58px #16244924;overflow-wrap:anywhere;line-height:1.65;font-size:14px}
.file-confirm::backdrop{background:#10214166}.file-confirm h3{font-size:18px;margin:0 0 10px}.file-confirm p{margin:8px 0}.file-confirm .version-controls{justify-content:flex-end;margin-top:18px}
@media(max-width:670px){.version{padding:10px}.versions{max-height:290px}}
</style>

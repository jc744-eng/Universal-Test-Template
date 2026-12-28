// Test fixture only. Never mount the retired cloud components in production.
import {build} from 'vite'
import vue from '@vitejs/plugin-vue'
const entry=process.cwd().replaceAll('\\','/')+'/virtual-legacy.js'
await build({configFile:false,define:{'process.env.NODE_ENV':'"production"'},logLevel:'error',plugins:[vue(),{
 name:'legacy-test-component',
 resolveId(id){if(id.replaceAll('\\','/')===entry)return entry},
 load(id){if(id===entry)return `
 import {createApp} from 'vue'
 import ElementPlus from 'element-plus'
 import 'element-plus/dist/index.css'
 import '/src/style.css'
 import '/src/workspace.css'
 import WorkspaceDeploy from '/src/components/WorkspaceDeploy.vue'
 import CloudAccounts from '/src/components/CloudAccounts.vue'
 import CloudModelManagerView from '/src/components/CloudModelManagerView.vue'
 import SingleInference from '/src/SingleInference.vue'
 import ManualWorkspace from '/src/components/ManualWorkspace.vue'
 const root = document.getElementById('app')
 const views = { deploy: WorkspaceDeploy, accounts: CloudAccounts, manager: CloudModelManagerView,
                 single: SingleInference, manual: ManualWorkspace }
 createApp(views[root.dataset.component]).use(ElementPlus).mount(root)`}
}], build:{outDir:'node_modules/.legacy-test',emptyOutDir:true,
 lib:{entry,formats:['iife'],name:'LegacyCheck',fileName:()=>'fixture.js',cssFileName:'fixture'}}})

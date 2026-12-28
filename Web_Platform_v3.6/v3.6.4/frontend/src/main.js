import { createApp, h } from 'vue'
import {
  ElAlert, ElButton, ElConfigProvider, ElDialog, ElIcon, ElOption,
  ElProgress, ElSelect, ElStep, ElSteps, ElTag,
} from 'element-plus'
import zhCn from 'element-plus/es/locale/lang/zh-cn'
import 'element-plus/es/components/alert/style/css'
import 'element-plus/es/components/button/style/css'
import 'element-plus/es/components/dialog/style/css'
import 'element-plus/es/components/icon/style/css'
import 'element-plus/es/components/progress/style/css'
import 'element-plus/es/components/select/style/css'
import 'element-plus/es/components/step/style/css'
import 'element-plus/es/components/steps/style/css'
import 'element-plus/es/components/tag/style/css'
import './style.css'
import './workspace.css'

import './workbench.css'
import './interface.css'
import App from './App.vue'

const app = createApp({
  render: () => h(ElConfigProvider, { locale: zhCn }, { default: () => h(App) }),
})
for (const component of [
  ElAlert, ElButton, ElDialog, ElIcon, ElOption, ElProgress, ElSelect, ElStep, ElSteps, ElTag,
]) app.component(component.name, component)
app.mount('#app')

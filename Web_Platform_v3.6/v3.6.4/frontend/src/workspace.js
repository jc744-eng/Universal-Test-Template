import {createApp} from 'vue'
import './style.css'
import WorkspaceOnce from './WorkspaceOnce.vue'
createApp(WorkspaceOnce, {enabled: document.querySelector('#app').dataset.workspace === 'attached'}).mount('#app')

import {ref} from 'vue'
export const liveLabel = ref('')
const key='utt.v4.selected'
export function chosen(){
  try {return localStorage.getItem(key)||''}catch{return ''}
}
export function choose(id){
  try {if(id)localStorage.setItem(key,id);else localStorage.removeItem(key)}catch{}
}

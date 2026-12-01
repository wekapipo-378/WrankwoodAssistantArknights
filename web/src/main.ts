import { createApp } from 'vue'
import App from './App.vue'
import './style.css'

// Globally prevent mouse wheel from accidentally mutating focused number inputs
document.addEventListener(
  'wheel',
  () => {
    const active = document.activeElement
    if (active instanceof HTMLInputElement && active.type === 'number') {
      active.blur()
    }
  },
  { passive: true },
)

createApp(App).mount('#app')

import { createApp } from "vue"
import App from "./App.vue"
import { router } from "./router"
import { initTheme } from "./composables/theme"
import { installRouteMemory } from "./composables/routeMemory"
import { isMockDataSource } from "./lib/config"
import { initScenario, readScenarioFromLocation } from "./api/synthetic/session"
import "./styles/main.css"

initTheme()
if (isMockDataSource()) {
  initScenario(readScenarioFromLocation(window.location.search))
}
installRouteMemory(router)
const app = createApp(App)
app.use(router)
app.mount("#app")

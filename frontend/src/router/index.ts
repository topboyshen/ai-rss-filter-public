import { createRouter, createWebHistory } from "vue-router"
import TodayPage from "@/pages/TodayPage.vue"
import NewsPage from "@/pages/NewsPage.vue"

export const router = createRouter({
  history: createWebHistory(),
  routes: [
    {
      path: "/",
      name: "today",
      component: TodayPage,
      meta: { title: "今日" },
    },
    {
      path: "/news",
      name: "news",
      component: NewsPage,
      meta: { title: "快讯" },
    },
    {
      path: "/events",
      name: "events",
      component: () => import("@/pages/EventsPage.vue"),
      meta: { title: "事件" },
    },
    {
      path: "/research",
      name: "research",
      component: () => import("@/pages/ResearchPage.vue"),
      meta: { title: "研究" },
    },
    {
      path: "/quality",
      name: "quality",
      component: () => import("@/pages/QualityPage.vue"),
      meta: { title: "模型质量" },
    },
    {
      path: "/:pathMatch(.*)*",
      name: "not-found",
      component: () => import("@/pages/NotFoundPage.vue"),
      meta: { title: "未找到" },
    },
  ],
})

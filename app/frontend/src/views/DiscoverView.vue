<script setup lang="ts">
import { RouterLink } from 'vue-router'
import Icon from '../components/Icon.vue'
import PageHeader from '../components/PageHeader.vue'
import { P0_ENABLED } from '../features'

const planned = [
  {
    icon: 'bell',
    title: '每月新书月报',
    desc: '默认每月 1 日 02:00（北京时间）自动生成，也可手动触发；支持主题新书、新版、作者新作、丛书补全与电子版线索。',
  },
  {
    icon: 'external',
    title: '来源可追溯的推荐',
    desc: '每条正式推荐附带真实来源链接、推荐类型与推荐理由；不编造推荐，不把重印当作新版。',
  },
  {
    icon: 'mark',
    title: '想买清单',
    desc: '月报推荐与快速查重未命中的书可加入想买清单，标记已购买后引导进入新增图书流程。',
  },
  {
    icon: 'star',
    title: '重点作者与主题追踪',
    desc: '优先追踪重点图书的作者、丛书与主题方向，跨月规范化去重，避免同一条反复出现。',
  },
]

const deferred = ['新书月报', '想买清单', '电子书补全与阅读', 'Excel / CSV 批量导入', '书架与层管理', '备份与恢复']
</script>

<template>
  <div class="page page--narrow discover-page">
    <PageHeader title="发现">
      <template #right>
        <span class="tag tag--outline">V1.1 规划</span>
      </template>
    </PageHeader>

    <section class="discover-hero" aria-label="发现页 V1.1 规划">
      <div class="discover-hero__text">
        <span class="discover-hero__eyebrow">MONTHLY DISCOVERY</span>
        <h2 class="discover-hero__title">每月新书，<br />值得等一等。</h2>
        <p class="discover-hero__desc">
          发现页将在 V1.1 为工作室整理值得关注的新书与新版，并支持加入想买清单。
          首期（V1.0）不生成月报，也不展示虚构推荐。
        </p>
      </div>
      <svg
        class="discover-hero__art"
        viewBox="0 0 160 140"
        fill="none"
        aria-hidden="true"
      >
        <path
          d="M8 104L79 130 151 67 141 58 79 108 13 96Z"
          fill="#12694d"
        />
        <g>
          <path d="M79 127 20 86l52-12-53 53Z" fill="#6fba96" stroke="#458967" stroke-width=".7" />
          <path d="M79 127 33 81l52-8-53 54Z" fill="#fbfcf6" stroke="#458967" stroke-width=".7" />
          <path d="M79 127 46 77l51-2-52 52Z" fill="#6fba96" stroke="#458967" stroke-width=".7" />
          <path d="M79 127 59 74l48 3-49 50Z" fill="#fbfcf6" stroke="#458967" stroke-width=".7" />
          <path d="M79 127 72 73l44 8-45 46Z" fill="#6fba96" stroke="#458967" stroke-width=".7" />
          <path d="M79 127 85 74l37 14-43 39Z" fill="#fbfcf6" stroke="#458967" stroke-width=".7" />
          <path d="M79 127 98 77l28 19-47 31Z" fill="#6fba96" stroke="#458967" stroke-width=".7" />
          <path d="M79 127 109 82l18 24-48 21Z" fill="#fbfcf6" stroke="#458967" stroke-width=".7" />
          <path d="M79 127 118 88l6 29-45 10Z" fill="#6fba96" stroke="#458967" stroke-width=".7" />
        </g>
        <path
          d="M79 127Q92 76 148 34L155 94Q111 101 79 127Z"
          fill="#147355"
        />
        <path d="M79 127Q101 77 148 52M79 127Q108 88 152 74" stroke="#89c3a5" fill="none" />
      </svg>
    </section>

    <section class="discover-planned">
      <div class="section-head">
        <h2 class="section-title">V1.1 计划包含</h2>
        <span class="section-hint">按设计方案第 5.7 节</span>
      </div>
      <ul class="planned-list">
        <li v-for="item in planned" :key="item.title" class="planned-item">
          <span class="planned-item__icon"><Icon :name="item.icon" :size="18" /></span>
          <div class="planned-item__body">
            <h3 class="planned-item__title">{{ item.title }}</h3>
            <p class="planned-item__desc">{{ item.desc }}</p>
          </div>
        </li>
      </ul>
    </section>

    <section class="discover-now">
      <div class="section-head">
        <h2 class="section-title">首期已可用</h2>
      </div>
      <div class="notice notice--green">
        <Icon name="checkCircle" :size="16" class="notice__icon" />
        <div class="notice__body">
          真实摄像头 EAN-13 扫码入库、书库搜索与筛选、图书详情与来源核对、A–E 层位书单、手动更换封面、AI 用量与预算设置；A01 按架入库验证已结束并归档。
        </div>
      </div>
      <div class="discover-actions">
        <RouterLink v-if="P0_ENABLED" to="/p0" class="btn btn--primary btn--sm">
          <Icon name="shield" :size="15" />查看入库验证
        </RouterLink>
        <RouterLink to="/" class="btn btn--outline btn--sm">回到书库</RouterLink>
      </div>
    </section>

    <section class="discover-deferred">
      <div class="section-head">
        <h2 class="section-title">后续版本开放</h2>
      </div>
      <div class="deferred-list">
        <span v-for="item in deferred" :key="item" class="deferred-chip">
          {{ item }}<span class="deferred-chip__ver">V1.1</span>
        </span>
      </div>
      <p class="hint" style="margin-top: 12px">
        上述功能当前均未上线，页面不会把未实现能力伪装成可用。电子书、月报与批量导入将在后续版本按验收清单逐步接入。
      </p>
    </section>
  </div>
</template>

<style scoped>
.discover-page {
  padding-bottom: 36px;
}

.discover-hero {
  position: relative;
  overflow: hidden;
  display: flex;
  align-items: stretch;
  gap: 10px;
  padding: 24px 20px;
  border-radius: 18px;
  background: var(--color-green-soft);
  color: #114e3a;
  isolation: isolate;
}

.discover-hero__text {
  position: relative;
  z-index: 1;
  flex: 1;
  min-width: 0;
  max-width: 460px;
}

.discover-hero__eyebrow {
  font-family: var(--font-mono);
  font-size: 10px;
  font-weight: 600;
  letter-spacing: 0.16em;
  color: #3c7460;
}

.discover-hero__title {
  margin-top: 12px;
  font-size: 26px;
  font-weight: 750;
  line-height: 1.36;
  letter-spacing: 0.4px;
  color: #0f4635;
}

.discover-hero__desc {
  margin-top: 12px;
  font-size: 13px;
  line-height: 1.8;
  color: #2d5f4e;
  max-width: 400px;
}

.discover-hero__art {
  position: absolute;
  right: -22px;
  bottom: -18px;
  width: 190px;
  height: auto;
  opacity: 0.92;
  z-index: 0;
}

@media (min-width: 640px) {
  .discover-hero {
    padding: 32px 32px;
  }

  .discover-hero__title {
    font-size: 32px;
  }

  .discover-hero__art {
    right: 8px;
    bottom: -14px;
    width: 240px;
  }
}

.discover-planned {
  margin-top: 26px;
}

.planned-list {
  border-top: 1px solid var(--color-line);
}

.planned-item {
  display: flex;
  align-items: flex-start;
  gap: 12px;
  padding: 14px 0;
  border-bottom: 1px solid var(--color-line);
}

.planned-item__icon {
  width: 36px;
  height: 36px;
  border-radius: 11px;
  background: var(--color-mist);
  color: #55615b;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  flex-shrink: 0;
  margin-top: 1px;
}

.planned-item__title {
  font-size: 14px;
  font-weight: 650;
  line-height: 1.45;
  color: var(--color-ink);
}

.planned-item__desc {
  margin-top: 3px;
  font-size: 12.5px;
  line-height: 1.7;
  color: var(--color-muted);
}

.discover-now {
  margin-top: 26px;
}

.discover-actions {
  display: flex;
  flex-wrap: wrap;
  gap: 9px;
  margin-top: 12px;
}

.discover-deferred {
  margin-top: 26px;
  padding-top: 20px;
  border-top: 1px solid var(--color-line);
}

.deferred-list {
  display: flex;
  flex-wrap: wrap;
  gap: 7px;
}

.deferred-chip {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  height: 30px;
  padding: 0 8px 0 10px;
  border-radius: 8px;
  background: var(--color-mist);
  color: #5b6560;
  font-size: 12px;
}

.deferred-chip__ver {
  font-family: var(--font-mono);
  font-size: 9.5px;
  letter-spacing: 0.04em;
  color: #8a938e;
  padding: 2px 4px;
  border-radius: 4px;
  background: #e9edeb;
}
</style>

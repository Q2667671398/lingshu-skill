// lingshu-skill 根入口：把仓库根的 SKILL.md 注册成 DSH 内嵌技能（bundled skill）。
// 零外部依赖：不 import 任何 @deepseek-ai/* 包（bundle 安装时内置包从插件真实路径解析不到）。
// 前置要求：需要 Python 3（brain.py 运行时依赖），缺失时技能内容会说明降级行为。

import { readFileSync } from 'node:fs'
import { fileURLToPath } from 'node:url'
import { dirname, join } from 'node:path'

// 子插件（启动注入 / 例行维护调度 / IM 桥接 / 群聊鉴权）也随根包一起激活。
// 它们此前是 cordis-plugin/ 下的独立子包，需要单独 tgz 安装进 profile——
// 插件商店只装根包，子包永远"没按上"。现改为根包 apply 时直接挂载，
// 商店一次安装全带上。两子包均零外部依赖，plugin.js 可直接 import。
//
// 降级声明（#71）：静态 import 意味着任一子插件文件缺失/语法损坏会让整个根包
// 激活失败（技能 + 另一子插件一并失效）。可接受的原因：子插件随根包同一
// bundle 发布、同一校验和守护，运行期缺失仅见于人为删改；届时按下面
// logger.error 的指引重装根包即可恢复。若未来要做真正的部分降级，需把
// import 改为动态 import() 并逐包 try/catch。
import * as startupPlugin from './cordis-plugin/lingshu-startup/plugin.js'
import * as cronPlugin from './cordis-plugin/lingshu-cron/plugin.js'
import * as imPlugin from './cordis-plugin/lingshu-im/plugin.js'
import * as guardPlugin from './cordis-plugin/lingshu-guard/plugin.js'

const here = dirname(fileURLToPath(import.meta.url))

/** 读仓库根 SKILL.md，返回剥离 frontmatter 后的正文；读不到则返回 undefined。 */
function loadSkillBody() {
  try {
    const raw = readFileSync(join(here, 'SKILL.md'), 'utf8')
    // 剥掉 YAML frontmatter（--- ... ---），registry 不需要它
    const m = raw.match(/^---\r?\n[\s\S]*?\r?\n---\r?\n?/)
    return m ? raw.slice(m[0].length).trimStart() : raw
  } catch {
    return undefined
  }
}

export const name = 'lingshu-skill'

// cordis 跨服务访问必须声明注入：直接访问 ctx.skills 会报
// "cannot get property "skills" without inject"，导致宿主激活失败并回滚安装。
export const inject = ['skills']

export function apply(ctx, config) {
  const content = loadSkillBody()
  if (content === undefined) {
    // LS-099（v5.69）：SKILL.md 缺失时仍挂载安全 guard！
    // 旧实现在技能文档注册失败时直接 return——guard 等安全组件也一起没挂，
    // IM 鉴权完全失效（裸奔）。技能文档只是"使用说明"，缺它不产生安全问题；
    // 安全组件必须无条件挂载。
    ctx.logger?.warn?.('lingshu-skill: SKILL.md not found next to index.js, bundled skill not registered'
      + '（安全组件仍会挂载——LS-099）')
  } else {
    ctx.skills.register({
      name: 'lingshu',
      description:
        'Brain-inspired persistent memory, persona and growth system for AI coding agents. ' +
        'Local-only, zero-dependency. Requires Python 3 on PATH (or configure the startup plugin).',
      whenToUse:
        '需要持久记忆、人格设定、成长记录或跨会话待办时使用；' +
        '需 Python 3，缺 Python 时 startup 注入不可用但技能文档仍可读。',
      content,
      // DSH validateDefinition 要求 source/provider 必须是 string，缺失时
      // `skill(name="lingshu")` 会抛 "source must be a string"（改进清单 #2）。
      source: 'bundled:lingshu',
      provider: 'lingshu-skill',
      // v3.53：必须声明资源根目录。DSH 的 runtimeCandidate 只在技能带 path/resourceBase
      // 时才把位置暴露给 list()；此前没给，子插件（startup/cron）就查不到 brain.py，
      // 注入与即记即存会**静默停摆**——2026-11-20 那次"记忆不录入了"就是这个。
      resourceBase: { kind: 'directory', path: here },
      invocation: { modelInvocable: true, userInvocable: true },
    })
  }

  // 挂载子插件：startup = 会话启动自动注入人格/记忆；cron = 做梦/清点/用量等例行维护。
  // 各自 try/catch：一个挂载失败不能拖垮另一个和技能注册本身。
  // 子插件配置透传（v3.25）：之前在 profile 里无论怎么配都传不进来，autoRecall/
  // autoCapture 这类开关等于写死。现在支持
  //   { startup: {...}, cron: {...}, im: {...} }
  // 以及更短的 { autoRecall: true }（等同 im 段），profile patch 与 bundle 配置都能用。
  const cfg = (config && typeof config === 'object') ? config : {}
  const imCfg = (cfg.im && typeof cfg.im === 'object') ? cfg.im : cfg
  try {
    startupPlugin.apply(ctx, cfg.startup || {})
  } catch (e) {
    ctx.logger?.error?.('lingshu-skill: startup 子插件挂载失败，启动注入不可用；重装根包可恢复', e)
  }
  try {
    cronPlugin.apply(ctx, cfg.cron || {})
  } catch (e) {
    ctx.logger?.error?.('lingshu-skill: cron 子插件挂载失败，例行维护不可用；重装根包可恢复', e)
  }
  // dsh-im 桥接：装了 dsh-im 才生效（未装时事件永不触发，服务探测为 undefined，纯空转）。
  try {
    imPlugin.apply(ctx, imCfg)
  } catch (e) {
    ctx.logger?.error?.('lingshu-skill: im 子插件挂载失败，IM 记忆召回/写回不可用；重装根包可恢复', e)
  }
  // 群聊鉴权：IM 会话里非 owner 只能调只读工具；桌面会话不受影响。
  // 配置透传（profile/bundle 可写 { guard: { shadow, owners, readOnlyAllow, logPath } }），
  // 没配时插件自己读 ~/.brain-memory/config.json 的 guard 段。默认 shadow=false（默认拦截）。
  try {
    guardPlugin.apply(ctx, cfg.guard || {})
  } catch (e) {
    ctx.logger?.error?.('lingshu-skill: guard 子插件挂载失败，IM 工具鉴权未生效（群聊请勿放开执行面）；重装根包可恢复', e)
  }
}

---
name: vr360-studio
description: 用一句话生成可拖动的 360° 全景 VR 导览单页（带热点讲解）。用户说“生成 XX 的 360 度全景 / 全景 VR 导览 / 全景地图 / 全景课件 / 720 全景 / 环视全景”时触发。全程只用内置生图 3 张 + 本地程序合成，不依赖外部 API Key。产出 2:1 等距柱状全景母版 + 单文件 HTML（内联 Pannellum，离线可用、可直接分享）。
---

# vr360-studio · 一句话生成 360° 全景导览

## 成品长什么样

一个自包含的 `.html`（双击即开、断网可用、发微信/邮件都能打开）：顶部标题栏、中间可拖拽/滚轮缩放/全屏的全景画面、几个蓝色讲解圆点（点了弹出卡片）、底部提示“拖动查看四周，点击圆点看讲解”。外加一张母版 `*_等距柱状_4096x2048.png`。

技术路线：「AI 出 3 张图 + 程序保几何」——
1. AI 画一张 4:1 环形长卷（相机在场地正中转一圈摊平）；
2. AI 参考长卷画天顶、天底各一张 1:1 方图；
3. 本地脚本把长卷**拉直**（消除 AI 的桶形畸变）→ 首尾环形对接 → 天顶天底按球面透视补上 → 输出标准 2:1 等距柱状全景 → 内嵌进单文件导览页。

适用：博物馆展厅、故居/书房、教室/课件场景、陵墓坑道、庙宇大殿、商场中庭、酒店大堂、景区亭台等**能站在中央环视一圈**的场地。纯室外大场景（整条街、整座山）不适用，提前说明。

## 开始前必须做两件事

1. **说清成本**：本流程用内置生图 3 张（长卷 1 + 天顶 1 + 天底 1），每张约 5–10 积分，合计约 15–30 积分；结构不合格才重抽，重抽另算。可选高清增强另需 4 次图像处理（用户没提放大清晰度就不做）。先把这句话告诉用户再动手。
2. **建全新项目目录**（绝不覆盖旧文件）：`~/Desktop/<主题>_360导览/`，里面 `gen/`（AI 原图与参考图）、`work/`（中间件与质检图），根目录放两个交付物：
   - `<主题>全景_等距柱状_4096x2048.png`（或 8192 版）
   - `<主题>360导览.html`

脚本在 `scripts/pano.py`，依赖 `python3 + pillow + numpy + scipy`（缺就 `pip install pillow numpy scipy`）。下文命令里的 `<S>` 指本 skill 目录；`E` 指项目目录。

## 流程（7 步）

### 第 1 步 · 定题面与讲解文案

从用户一句话里取：**主题名**（原话里的地名/场景名，不许换）、**标题**（`<主题> · 360° 导览`，用户另指定则从客户）、**展点清单 3–5 个**（主角 + 左右两侧/后方最显眼的东西 + 天顶/地面特色）。

每个热点写：一行短标题（4–8 字）+ 2–3 句讲解，口语句子写连贯，不用编号清单腔。**讲解只能写画面里真实看得到的东西**（画面有骨架才写骨架，别编造“讲解牌上写着…”）；看不到的宁可不写。等全景图出来后对照画面再核定一遍文案。

### 第 2 步 · 出 3 张图（成本所在，一次到位）

先读 `references/prompts.md`，按场景填好模板。顺序与调用方式：

1. 生成长卷：`ImageGen`，`aspect_ratio: "4:1"`，`name: "strip_360"`，`output_dir: "<E>/gen"`。
   （ImageGen 是延迟工具：先 ToolSearch 查 `ImageGen`，再 DeferExecuteTool 调用；参数为
   `{prompt, aspect_ratio, name, output_dir, images?}`，每张图一次调用。）
2. 跑 `python3 <S>/scripts/pano.py refs --strip <E>/gen/strip_360.png --outdir <E>/gen`，得到
   `ref_strip_full.jpg`、`ref_strip_top.jpg`、`ref_strip.jpg`。
3. 天顶：`ImageGen` + `images: ["<E>/gen/ref_strip_full.jpg","<E>/gen/ref_strip_top.jpg"]`，
   `aspect_ratio: "1:1"`，`name: "cap_up"`；天底：`images: ["<E>/gen/ref_strip.jpg"]`，
   `aspect_ratio: "1:1"`，`name: "cap_down"`。两张相互独立，可同一条消息并行发起。

出图后**立刻目检**（用看图工具看原图或 `pano.py crops` 后的首尾局部）：
- 长卷：有没有并排双柱、断柱、开间忽宽忽窄、主体出现两次、文字/水印、开间数量对不对；
- 天顶：最外圈是不是只有素线脚/素墙——**四边四角有没有柱头、拱门、门窗**（有就必须重抽，这是“仰视残影”的头号来源）；
- 天底：中心图案是否居中、外圈是否素净（不要大件家具/人物）。
不合格只重抽那一张，重抽时照抄原提示词的硬约束（并列柱/残缺柱/外圈禁立面构件/禁止文字）。

### 第 3 步 · 定裁切线（cut0 / cut1）

AI 长卷首尾常有半根断柱、重复开间或重叠段，要裁掉一圈再环形对接。

```bash
python3 <S>/scripts/pano.py analyze --strip <E>/gen/strip_360.png     # 看漂移幅度、自动推荐 cut
python3 <S>/scripts/pano.py crops   --strip <E>/gen/strip_360.png --outdir <E>/work/crops
```
看 `crops/` 里的 `strip_head.jpg`、`strip_tail.jpg`、`strip_seam_join.jpg`（中间竖线 = 长卷 x=0 处天然接缝）：
把 `cut0` 放在首段素墙里（切掉断柱/重复段之后），`cut1` 放在尾段素墙里；保留宽度 `cut1-cut0`
取 0.78W–0.88W。**切线绝不能落在柱、门洞、玻璃展柜上**（结构对不上会留竖缝）。
另一个硬约束：让主体落在保留段的中间——程序把 θ=0 自动映射到长卷 x=W/2，所以只要长卷
主体在横向 50% 就天然对齐，不用额外设参数。

### 第 4 步 · 合成并质检（先量后修）

写一个 `<E>/work/config.json`（字段含义与调参见 `references/params.md`，可直接抄
`<S>/references/example_dinosaur.json`）：

```json
{
  "strip": {"cut0": 594, "cut1": 3952},
  "rectify": {"enabled": true},
  "periodic": {"tone": true},
  "caps": {"KU": 1.5, "KD": 1.56, "UP": [33.0, 36.0], "DN": [34.0, 38.0]},
  "out": {"w": 4096, "h": 2048}
}
```

```bash
python3 <S>/scripts/pano.py compose --strip <E>/gen/strip_360.png \
    --up <E>/gen/cap_up.png --down <E>/gen/cap_down.png \
    --config <E>/work/config.json --out <E>/work/equirect.png
python3 <S>/scripts/pano.py views --equirect <E>/work/equirect.png \
    --outdir <E>/work/qa --preset --sheet <E>/work/qa/sheet.jpg
python3 <S>/scripts/pano.py views --equirect <E>/work/equirect.png --outdir <E>/work/qa \
    --view "<seam_yaw>,5,110,seam" --view "<seam_yaw>,55,90,seam_up" --view "<seam_yaw>,-45,90,seam_dn"
```
`compose` 输出一行 JSON：`drift_top/drift_bot`（拉直幅度）、`seam_before`（对齐前接缝棱边高差）、
`align`（自动对齐拟合量）、`seam_check`（成品接缝棱边高差 中位/最大）、`seam_yaw`（接缝方位，填进上面命令）、
`cap_valid`、`gain_up/gain_dn`。**接缝纵向对齐由程序自动完成**（裁切后测边缘图互相关 + 实测水平棱边精修，
再做全高色调匹配和低频宽带融合），不需要手填残差表；判据看 `seam_check` 中位 ≤1px、最大 ≤2–3px。
然后**逐张看图**，对着 `references/qa.md` §二 的 5 条判据过关：
水平线直、穹顶同心正圆、接缝三视角无痕、地面花纹不压墙脚、主体在正中。
不过关按 `references/qa.md` §四 故障表处理：先量（输出数值/视角图）再改参数，**不许靠猜**。
几何（拉直/裁切）没对之前，不要动色调和羽化——顺序错了只会白花时间。
若 `seam_check` 最大高差仍 >3px，多半是两侧内容结构对不上（切线切到同一开间的不同相位/带结构的列），
用 `crops` 换到同一相位素墙重跑 compose（零积分），不要指望后期色调掩盖。

默认参数（KU 1.5 / KD 1.56 / UP 33–36 / DN 34–38）适用于圆形内景；天顶是天/树冠等户外
场景时按 params.md §4 微调。改这些参数不花积分，放心迭代到过检。

### 第 5 步 ·（可选）2× 高清增强

只有用户在意“放大清楚”时才做，成本 4 次图像处理：

1. `pano.py tile split --equirect <E>/work/equirect.png --outdir <E>/work/tiles`
   → 4 张 2048×1024 的 `tile_*.jpg`（已先滚转 1/4 圈，把切缝挪到避开主体的位置）。
2. 用本机可用的图像增强能力（如内置 `buddy-image-processing` 的 `enhance`，2048×1024→4096×2048）
   把 4 张各放大 2 倍，结果放回 `tiles/` 同名覆盖。
3. `pano.py tile stitch --tiles <E>/work/tiles --out <E>/work/equirect_8192.png` → 8192×4096、
   自动逆滚转 + 四条拼缝羽化。
4. 再跑一次 `views` 抽看；若增强版某区域反而更差（低对比重复纹样最典型，如地面拼花），
   把第 4 步的 4096 成品 2× 平滑插值后羽化贴回该区域——**绝大多数全景不需要增强也已经够清楚**。
5. 交付用 8192 PNG 作母版；内嵌 HTML 前把图转 JPEG q91（`PIL` 保存 `quality=91, subsampling=1`），
   6–7 MB 即可，再大手机加载慢。

### 第 6 步 · 生成单文件导览页

写 `<E>/work/page.json`（示例见 `<S>/references/example_page_dinosaur.json`）：

```json
{
  "title": "自然博物馆恐龙展厅 · 360° 导览",
  "eyebrow": "展点讲解",
  "tip": "拖动查看四周，点击圆点看讲解",
  "accent": "#2C6BED",
  "start": {"yaw": 0, "pitch": 5, "hfov": 108, "minHfov": 42, "maxHfov": 125, "minPitch": -80, "maxPitch": 82},
  "hotspots": [
    {"id": "hero", "yaw": 0, "pitch": -4, "title": "中央主体", "text": "两句连贯的讲解。"}
  ]
}
```

```bash
python3 <S>/scripts/pano.py html --image <E>/work/equirect.jpg --config <E>/work/page.json --out <E>/<主题>360导览.html
```
热点 yaw/pitch 的确定：先用 `views` 渲染目标方向（`--view "<yaw>,<pitch>,60,x"`）确认目标居中，
再填坐标；圆点默认在仰角 62° 附近指天顶、−4 ~ −10° 指地面/展柜。文案和热点都改完只重跑这一步，
**不花积分**。

校验：`pano.py html` 会报 `html_mb`；再用本机可用的浏览器/截图工具打开这个本地 html 核 4 件事
（见 `references/qa.md` §三）：画面正常渲染、圆点数=热点数、点圆点弹出对应卡片、无脚本报错。
没有浏览器工具就至少确认文件大小 8–12 MB、与源图 md5 一致（解码 pano-data 自检）。

### 第 7 步 · 交付

`present_files` 同时给出 html（优先展示）和母版 PNG。回复里讲清：
- 文件在哪、双击就能开；拖动转一圈、滚轮/双指缩放、右上角可全屏；断网也能看；
- 想发朋友圈/微信群直接发那个 html 文件即可；手机浏览器也能开；
- 本地预览面板打开时若遇显示异常，用外部浏览器打开同一文件为准；
- 本次实际消耗：生图 3 张（+增强 4 次，如有）；改文案/热点不花积分；
- 可选项：要改讲解词/加圆点告诉我就行，不用重新出图。

## 硬规则（踩过的坑，一条都别省）

1. **先量后修**：任何“看着不对”先跑 `analyze/compose/views` 拿数字和视角图，再改参数；几何没对齐前不调色、不羽化。
2. **接缝只允许落在素面**（素墙/素地面/素天花），不在柱、门、柜、文字、主角上。
3. **拉直不能省**：AI 长卷必有桶形畸变（顶部可弯 100px 量级），靠调色和羽化永远盖不住；只要 `drift ≥ 6px` 就必须拉直。
   **拉直之后还有中段残差要测**：`make_periodic` 的自动接缝对齐（`align=true` + `refine=true`）必须开着；交付前看 `seam_check` 中位 ≤1px、最大 ≤2–3px，否则换切口或查 `seam_top/bot`，不许只靠肉眼说“看不出来”。
4. **天顶外圈只许素线脚**、**天底外圈要素净**；天底花纹不能压到墙脚（`KD ≈ 1.34 / r_花纹边`）。
5. **不编造画面**：讲解词、标题只写画面里确实存在的东西；不写品牌、不写“扫码”等不存在的元素。
6. **每张成品必须过 QA**：合成数值 + 必看视角（含接缝三视角）+ 浏览器实测，三样齐才交付；没看过的角度不许说“没问题”。
7. **成本闸门**：生图只 3 张；只有结构性缺陷才重抽；热点/文案/配色/视野参数一律只重跑 `html`。
8. **模板资产不可改坏**：`assets/pannellum.js` 里的 `__PANORAMA_BLOB__` 补丁、`page.css` 的圆点/卡片类名与 `html` 模板配套；要换配色改 `page.json` 的 `accent` 即可（模板会自动替换主色及 rgba）。
9. **不覆盖旧文件**：每次新建 `<主题>_360导览/` 目录；交付文件名带主题名。

## Resources

- `scripts/pano.py` — 全部子命令：`refs`（参考图）、`analyze`（漂移/裁切建议）、`crops`（首中尾与首尾对接图）、`compose`（拉直+周期化+天顶天底合成）、`views`（透视视角/联系表）、`html`（单文件导览页）、`tile split|stitch`（可选高清增强分块/回拼）。`python3 pano.py <子命令> -h` 看参数。
- `references/prompts.md` — 三张图的提示词模板、必留硬约束、参考图用法、重抽判断标准（出图前必读）。
- `references/params.md` — 裁切线、拉直、周期对接、天顶天底映射（KU/KD/UP/DN 的公式与选法）、热点坐标（调参必读）。
- `references/qa.md` — 数值体检表、必看视角清单、浏览器实测、故障对照表、成本纪律（交付前对照）。
- `references/example_dinosaur.json` / `example_page_dinosaur.json` — 恐龙展厅定版合成参数与页面配置样例。
- `assets/pannellum.css` / `pannellum.js`（2.5.7，含离线 Blob 补丁）/ `page.css` — 单文件导览页的内联资源。
- `README.md` — 给使用者看的安装与使用说明（可以直接转述给用户）。

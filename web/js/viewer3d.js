// 交互式 3D 装箱查看器（Three.js）。坐标单位：米；X = 长度（装货方向），Y = 宽度，Z = 高度。
// 每类货物一个 InstancedMesh，几千件货物也只需少量绘制调用；高亮 / 分段 / 透明等
// 交互只改本地数据，不需要请求服务器。动画演示时货物按装柜顺序逐件从上方落下。
import {
  BoxGeometry, BufferGeometry, CanvasTexture, Color, DirectionalLight, EdgesGeometry,
  Float32BufferAttribute, GridHelper, Group, HemisphereLight, InstancedMesh, LineBasicMaterial,
  LineSegments, Matrix4, MeshLambertMaterial, OrbitControls, PerspectiveCamera, Raycaster, Scene,
  Sprite, SpriteMaterial, Vector2, Vector3, WebGLRenderer,
} from '../vendor/three-0.186.1.bundle.min.js';
import { categoryColor, escapeHtml, g, typeLabel } from './format.js';

const GHOST_COLOR = '#D8D9D5';
const BOX_EDGES = [[0, 1], [1, 2], [2, 3], [3, 0], [4, 5], [5, 6], [6, 7], [7, 4], [0, 4], [1, 5], [2, 6], [3, 7]];
// 动画演示（「中」速，单位秒）：每件货下落 FALL，落地后压缩回弹 SETTLE；
// 相邻两件的出发间隔不超过 MAX_GAP，件数多时全部货物在 SPAWN 秒内依次出发。
const DROP = { SPAWN: 10, MAX_GAP: 0.25, FALL: 0.6, SETTLE: 0.18, SQUASH: 0.08 };
const VIEW_DIRECTIONS = {
  iso: [1.65, -1.55, 1.0],   // 与原 Plotly 视角一致
  top: [0, -0.001, 1],       // 俯视（略微倾斜，避免与竖直轴共线）
  side: [0, -1, 0.0001],     // 侧视：看到 长 × 高
  end: [-1, 0, 0.0001],      // 端视：沿长度方向看到 宽 × 高
};

function webglAvailable() {
  try {
    const canvas = document.createElement('canvas');
    return !!(window.WebGL2RenderingContext && canvas.getContext('webgl2'))
      || !!(window.WebGLRenderingContext && canvas.getContext('webgl'));
  } catch {
    return false;
  }
}

function makeLabel(text, worldHeight) {
  const canvas = document.createElement('canvas');
  const ctx = canvas.getContext('2d');
  const font = '600 44px Inter, "PingFang SC", "Microsoft YaHei", sans-serif';
  ctx.font = font;
  const width = Math.ceil(ctx.measureText(text).width) + 24;
  canvas.width = width;
  canvas.height = 64;
  ctx.font = font;
  ctx.fillStyle = '#5B6472';
  ctx.textBaseline = 'middle';
  ctx.fillText(text, 12, 34);
  const texture = new CanvasTexture(canvas);
  texture.anisotropy = 4;
  const sprite = new Sprite(new SpriteMaterial({ map: texture, depthTest: false, transparent: true }));
  sprite.scale.set(worldHeight * (width / 64), worldHeight, 1);
  sprite.renderOrder = 5;
  return sprite;
}

export class PlanViewer {
  /**
   * @param {HTMLElement} host   画布容器
   * @param {{tooltip: HTMLElement, info: HTMLElement}} ui
   */
  constructor(host, ui) {
    this.host = host;
    this.ui = ui;
    this.supported = webglAvailable();
    this.state = { highlight: new Set(), region: null, translucent: true, edges: true };
    this.categories = new Map();
    this.anim = null;            // 正在播放的动画演示
    this.onAnimation = null;     // (playing: boolean) => void，动画开始 / 结束时通知页面
    if (!this.supported) return;

    this.renderer = new WebGLRenderer({ antialias: true });
    this.renderer.setPixelRatio(Math.min(window.devicePixelRatio || 1, 2));
    host.appendChild(this.renderer.domElement);

    this.scene = new Scene();
    this.scene.background = new Color('#F6F6F3');
    this.camera = new PerspectiveCamera(36, 1, 0.01, 1000);
    this.camera.up.set(0, 0, 1);

    const hemi = new HemisphereLight(0xffffff, 0x8f97a6, 2.1);
    hemi.position.set(0, 0, 1);
    const key = new DirectionalLight(0xffffff, 1.9);
    key.position.set(1, -1.2, 2);
    const fill = new DirectionalLight(0xffffff, 0.55);
    fill.position.set(-1.4, 1, 0.6);
    this.scene.add(hemi, key, fill);

    this.content = new Group();
    this.scene.add(this.content);
    this.unitBox = new BoxGeometry(1, 1, 1);

    this.controls = new OrbitControls(this.camera, this.renderer.domElement);
    this.controls.enableDamping = true;
    this.controls.dampingFactor = 0.14;
    this.controls.screenSpacePanning = true;
    this.controls.addEventListener('change', () => this.requestRender());

    this.raycaster = new Raycaster();
    this.pointer = new Vector2();
    this.pointerEvent = null;
    const el = this.renderer.domElement;
    el.addEventListener('pointermove', (e) => this.onPointerMove(e));
    el.addEventListener('pointerleave', () => this.hideTip());
    el.addEventListener('pointerdown', () => this.hideTip());

    this.resizeObserver = new ResizeObserver(() => this.resize());
    this.resizeObserver.observe(host);
    this.resize();
  }

  // ---------------- 方案 ---------------- //
  setPlan(plan) {
    if (!this.supported) return;
    this.resize(); // 结果区刚显示时，先同步画布尺寸再计算视角
    this.clearContent();
    const [L, W, H] = plan.container.map(Number);
    this.dims = [L, W, H];
    this.total = plan.packing_plan.length;
    // 方案 boxes 第 10 列为「不可压」（旧方案没有这一列）
    this.noStack = new Set((plan.boxes || []).flatMap((box, io) => (box[9] ? [io] : [])));
    this.categories = new Map();
    plan.packing_plan.forEach((item) => {
      const io = item.box_info.input_order;
      if (!this.categories.has(io)) this.categories.set(io, { io, items: [], slots: [] });
      this.categories.get(io).items.push(item);
    });
    for (const cat of this.categories.values()) {
      cat.material = new MeshLambertMaterial({
        color: categoryColor(cat.io), polygonOffset: true, polygonOffsetFactor: 1, polygonOffsetUnits: 1,
      });
      cat.mesh = new InstancedMesh(this.unitBox, cat.material, cat.items.length);
      cat.mesh.frustumCulled = false; // 动画中的货物在落位上方，不能按静止时的包围球裁剪
      cat.mesh.userData.cat = cat;
      this.content.add(cat.mesh);
    }

    // 集装箱线框
    const frameGeom = new EdgesGeometry(new BoxGeometry(L, W, H));
    const frame = new LineSegments(frameGeom, new LineBasicMaterial({ color: 0x263142 }));
    frame.position.set(L / 2, W / 2, H / 2);
    this.content.add(frame);

    // 地面网格（XY 平面）
    const size = Math.ceil(Math.max(L, W) * 1.5);
    const grid = new GridHelper(size, Math.min(size * 2, 80), 0xC9CCC5, 0xE1E3DE);
    grid.rotation.x = Math.PI / 2;
    grid.position.set(L / 2, W / 2, -0.002);
    this.content.add(grid);

    // 坐标轴文字：明确长 / 宽 / 高 与装货方向
    const unit = Math.max(L, W, H) * 0.045;
    const lengthLabel = makeLabel(`长 Length ${g(L)} m →`, unit);
    lengthLabel.position.set(L / 2, -unit * 5, 0); // 放在柜子前方地面，避免压在货物上
    const widthLabel = makeLabel(`宽 Width ${g(W)} m`, unit);
    widthLabel.position.set(L + unit * 5, W / 2, 0);
    const heightLabel = makeLabel(`高 Height ${g(H)} m`, unit);
    heightLabel.position.set(-unit * 0.6, -unit * 0.6, H + unit * 0.9);
    this.content.add(lengthLabel, widthLabel, heightLabel);

    this.edgeLines = new LineSegments(new BufferGeometry(),
      new LineBasicMaterial({ color: 0x141B26, transparent: true, opacity: 0.5 }));
    this.content.add(this.edgeLines);

    this.hoverBox = new LineSegments(new EdgesGeometry(this.unitBox),
      new LineBasicMaterial({ color: 0xF59E0B, depthTest: false, transparent: true }));
    this.hoverBox.renderOrder = 10;
    this.hoverBox.visible = false;
    this.content.add(this.hoverBox);

    this.update();
    this.setView('iso');
  }

  clearContent() {
    this.cancelAnimation();
    this.hideTip();
    for (const child of [...this.content.children]) {
      child.traverse((obj) => {
        if (obj.geometry && obj.geometry !== this.unitBox) obj.geometry.dispose();
        if (obj.material) {
          if (obj.material.map) obj.material.map.dispose();
          obj.material.dispose();
        }
      });
      this.content.remove(child);
      if (child.isInstancedMesh) child.dispose();
    }
  }

  // ---------------- 显示状态 ---------------- //
  setHighlight(categories) { this.state.highlight = new Set(categories); this.update(); }
  setRegion(region) { this.state.region = region; this.update(); }

  // 半透明 / 边框只改外观，不打断正在播放的动画
  setTranslucent(on) {
    this.state.translucent = on;
    if (!this.supported || !this.dims) return;
    this.applyMaterials();
    this.requestRender();
  }

  setEdges(on) {
    this.state.edges = on;
    if (!this.supported || !this.dims) return;
    this.edgeLines.visible = on && this.edgeCount > 0;
    this.requestRender();
  }

  inRegion(pos) {
    const r = this.state.region;
    if (!r) return true;
    const eps = 1e-9;
    return pos[0] >= r[0] - eps && pos[0] <= r[1] + eps && pos[1] >= r[2] - eps && pos[1] <= r[3] + eps
      && pos[2] >= r[4] - eps && pos[2] <= r[5] + eps;
  }

  applyMaterials() {
    const { highlight, translucent } = this.state;
    for (const cat of this.categories.values()) {
      const selected = highlight.has(cat.io + 1);
      const opacity = selected ? (translucent ? 0.42 : 1) : 0.08;
      cat.material.color.set(selected ? categoryColor(cat.io) : GHOST_COLOR);
      const transparent = opacity < 1;
      if (cat.material.transparent !== transparent) cat.material.needsUpdate = true;
      cat.material.transparent = transparent;
      cat.material.opacity = opacity;
      cat.material.depthWrite = !transparent;
      cat.selected = selected;
    }
  }

  /** 按当前高亮与分段重建全部货物（正在播放的动画随之结束，直接显示最终画面）。 */
  update() {
    if (!this.supported || !this.dims) return;
    this.cancelAnimation();
    this.applyMaterials();
    const matrix = new Matrix4();
    const edgePositions = [];
    let shown = 0;
    for (const cat of this.categories.values()) {
      cat.slots = [];
      for (const item of cat.items) {
        if (!this.inRegion(item.position)) continue;
        cat.mesh.setMatrixAt(cat.slots.length, setBoxMatrix(matrix, item));
        cat.slots.push(item);
        if (cat.selected) {
          shown += 1;
          pushBoxEdges(edgePositions, item);
        }
      }
      cat.mesh.count = cat.slots.length;
      cat.mesh.visible = cat.slots.length > 0;
      cat.mesh.instanceMatrix.needsUpdate = true;
      cat.mesh.computeBoundingBox();
      cat.mesh.computeBoundingSphere();
    }
    this.shown = shown;
    this.setEdgeGeometry(edgePositions);
    this.hoverBox.visible = false;
    this.renderInfo();
    this.requestRender();
  }

  setEdgeGeometry(positions) {
    this.edgeLines.geometry.dispose();
    const geometry = new BufferGeometry();
    geometry.setAttribute('position', new Float32BufferAttribute(positions, 3));
    this.edgeLines.geometry = geometry;
    this.edgeCount = positions.length / 72; // 每件 12 条边 × 2 个顶点 × 3 个坐标
    this.edgeLines.visible = this.state.edges && this.edgeCount > 0;
  }

  renderInfo() {
    if (!this.ui.info) return;
    const a = this.anim;
    this.ui.info.textContent = a
      ? `动画演示中　当前显示 ${a.still + a.landed} / ${this.total} 件`
      : `当前显示 ${this.shown} / ${this.total} 件`;
  }

  // ---------------- 动画演示 ---------------- //
  get playing() { return !!this.anim; }

  /**
   * 选中（高亮）的货物按装柜顺序逐件从上方落下，其余货物保持原样。
   * @param {{categories?: Iterable<number>|null, speed?: number}} options
   *   categories：只让这些类别（类别号从 1 起）落下；speed：播放倍速（1 为「中」速）
   * @returns {boolean} 有货物可演示时返回 true
   */
  play({ categories = null, speed = 1 } = {}) {
    if (!this.supported || !this.dims) return false;
    this.finishAnimation();
    const only = categories ? new Set(categories) : null;
    const moving = [];
    for (const cat of this.categories.values()) {
      if (cat.selected && (!only || only.has(cat.io + 1))) moving.push(...cat.slots);
    }
    if (!moving.length) return false;

    const order = loadingOrder(moving);
    const rank = new Map(order.map((item, i) => [item, i]));
    const entries = new Array(order.length);
    const matrix = new Matrix4();
    const edgePositions = [];
    let still = 0;
    // 每类的实例重排为「不动的在前、要落下的按顺序在后」，播放时只需逐步增加实例数
    for (const cat of this.categories.values()) {
      const stay = cat.slots.filter((item) => !rank.has(item));
      const fall = cat.slots.filter((item) => rank.has(item)).sort((a, b) => rank.get(a) - rank.get(b));
      cat.slots = stay.concat(fall);
      cat.base = stay.length;
      cat.started = 0;
      stay.forEach((item, k) => {
        cat.mesh.setMatrixAt(k, setBoxMatrix(matrix, item));
        if (cat.selected) {
          still += 1;
          pushBoxEdges(edgePositions, item);
        }
      });
      fall.forEach((item, k) => { entries[rank.get(item)] = { item, cat, slot: stay.length + k }; });
      cat.mesh.count = stay.length;
      cat.mesh.instanceMatrix.needsUpdate = true;
    }
    // 边框按「不动的 → 落下顺序」排列，播放时只画已经落地的部分
    for (const e of entries) pushBoxEdges(edgePositions, e.item);
    this.setEdgeGeometry(edgePositions);
    this.edgeLines.geometry.setDrawRange(0, still * 24);

    const gap = Math.min(DROP.MAX_GAP, DROP.SPAWN / entries.length);
    entries.forEach((e, i) => { e.start = i * gap; });
    this.anim = {
      entries, speed, still, t: 0, last: 0, started: 0, landed: 0, settled: 0,
      height: Math.min(2, Math.max(0.8, this.dims[2] * 0.55)), // 每件货从自身落位上方这个高度开始下落
    };
    this.hideTip();
    this.renderInfo();
    if (this.onAnimation) this.onAnimation(true);
    this.requestRender();
    return true;
  }

  setSpeed(speed) { if (this.anim) this.anim.speed = speed; }

  stepAnimation(now) {
    const a = this.anim;
    const dt = a.last ? Math.min(0.05, (now - a.last) / 1000) : 0; // 切到后台再回来时不跳过
    a.last = now;
    a.t += dt * a.speed;
    const { entries } = a;
    while (a.started < entries.length && entries[a.started].start <= a.t) {
      const { cat } = entries[a.started];
      a.started += 1;
      cat.started += 1;
      cat.mesh.count = cat.base + cat.started;
    }
    const landed = a.landed;
    while (a.landed < a.started && a.t - entries[a.landed].start >= DROP.FALL) a.landed += 1;
    const matrix = new Matrix4();
    for (let i = a.settled; i < a.started; i++) {
      const e = entries[i];
      e.cat.mesh.setMatrixAt(e.slot, setDropMatrix(matrix, e.item, (a.t - e.start) / DROP.FALL, a.height));
      e.cat.mesh.instanceMatrix.needsUpdate = true;
    }
    const done = DROP.FALL + DROP.SETTLE;
    while (a.settled < a.landed && a.t - entries[a.settled].start >= done) a.settled += 1;
    if (a.landed !== landed) {
      this.edgeLines.geometry.setDrawRange(0, (a.still + a.landed) * 24);
      this.renderInfo();
    }
    if (a.settled === entries.length) this.endAnimation();
  }

  /** 立即结束动画，所有货物直接落到最终位置（「跳过」）。 */
  finishAnimation() {
    const a = this.anim;
    if (!a) return;
    const matrix = new Matrix4();
    for (let i = a.settled; i < a.entries.length; i++) {
      const e = a.entries[i];
      e.cat.mesh.setMatrixAt(e.slot, setBoxMatrix(matrix, e.item));
      e.cat.mesh.instanceMatrix.needsUpdate = true;
    }
    this.endAnimation();
  }

  endAnimation() {
    for (const cat of this.categories.values()) {
      cat.mesh.count = cat.slots.length;
      cat.mesh.computeBoundingBox();
      cat.mesh.computeBoundingSphere();
    }
    this.edgeLines.geometry.setDrawRange(0, Infinity);
    this.anim = null;
    this.renderInfo();
    this.requestRender();
    if (this.onAnimation) this.onAnimation(false);
  }

  /** 丢弃动画状态（随后会整体重建画面）。 */
  cancelAnimation() {
    if (!this.anim) return;
    this.anim = null;
    if (this.onAnimation) this.onAnimation(false);
  }

  // ---------------- 相机 ---------------- //
  setView(name) {
    if (!this.supported || !this.dims) return;
    const [L, W, H] = this.dims;
    const center = new Vector3(L / 2, W / 2, H / 2);
    const radius = 0.5 * Math.hypot(L, W, H);
    const vfov = (this.camera.fov * Math.PI) / 180;
    const hfov = 2 * Math.atan(Math.tan(vfov / 2) * this.camera.aspect);
    const distance = (radius / Math.sin(Math.min(vfov, hfov) / 2)) * 1.12; // 留出坐标文字的位置
    const dir = new Vector3(...(VIEW_DIRECTIONS[name] || VIEW_DIRECTIONS.iso)).normalize();
    this.camera.position.copy(center).addScaledVector(dir, distance);
    this.camera.near = distance / 200;
    this.camera.far = distance * 20;
    this.camera.updateProjectionMatrix();
    this.controls.target.copy(center);
    this.controls.minDistance = radius * 0.15;
    this.controls.maxDistance = distance * 6;
    this.controls.update();
    this.requestRender();
  }

  resize() {
    if (!this.supported) return;
    const width = this.host.clientWidth || 1;
    const height = this.host.clientHeight || 1;
    this.renderer.setSize(width, height, false);
    this.camera.aspect = width / height;
    this.camera.updateProjectionMatrix();
    this.requestRender();
  }

  requestRender() {
    if (!this.supported || this.frame) return;
    this.frame = requestAnimationFrame((now) => {
      this.frame = 0;
      if (this.anim) this.stepAnimation(now);
      this.controls.update(); // 阻尼未停止时会再次触发 change → 继续下一帧
      this.renderer.render(this.scene, this.camera);
      if (this.anim) this.requestRender();
      else if (this.pointerEvent) this.pick();
    });
  }

  /** 返回当前画面的 PNG（Blob）。 */
  snapshot() {
    return new Promise((resolve) => {
      this.renderer.render(this.scene, this.camera);
      this.renderer.domElement.toBlob(resolve, 'image/png');
    });
  }

  // ---------------- 悬停提示 ---------------- //
  onPointerMove(event) {
    if (event.buttons || this.anim) { this.hideTip(); return; } // 拖动旋转或动画播放时不做拾取
    this.pointerEvent = event;
    this.requestRender();
  }

  pick() {
    const event = this.pointerEvent;
    this.pointerEvent = null;
    const rect = this.renderer.domElement.getBoundingClientRect();
    this.pointer.set(((event.clientX - rect.left) / rect.width) * 2 - 1,
      -((event.clientY - rect.top) / rect.height) * 2 + 1);
    this.raycaster.setFromCamera(this.pointer, this.camera);
    const meshes = [...this.categories.values()].filter((c) => c.selected && c.mesh.visible).map((c) => c.mesh);
    const hit = this.raycaster.intersectObjects(meshes, false)[0];
    if (!hit || hit.instanceId === undefined) { this.hideTip(); return; }
    const item = hit.object.userData.cat.slots[hit.instanceId];
    if (!item) { this.hideTip(); return; }
    const [x, y, z] = item.position;
    const [l, w, h] = item.dimensions;
    this.hoverBox.scale.set(l * 1.002, w * 1.002, h * 1.002);
    this.hoverBox.position.set(x + l / 2, y + w / 2, z + h / 2);
    this.hoverBox.visible = true;
    this.renderer.render(this.scene, this.camera);
    this.showTip(item, event.clientX - rect.left, event.clientY - rect.top, rect);
  }

  showTip(item, px, py, rect) {
    const tip = this.ui.tooltip;
    if (!tip) return;
    const info = item.box_info;
    const [dl, dw, dh] = info.original_dimensions;
    const [x, y, z] = item.position;
    const desc = info.desc ? `${escapeHtml(info.desc)}<br>` : '';
    const noStack = this.noStack && this.noStack.has(info.input_order) ? '｜不可压' : '';
    tip.innerHTML = `<b>箱号 ${info.number}</b>｜类别 ${info.input_order + 1}｜${escapeHtml(typeLabel(info.type))}${noStack}<br>`
      + `${desc}尺寸 ${g(dl)}×${g(dw)}×${g(dh)} m｜重量 ${g(info.weight)} kg<br>`
      + `摆放 ${g(item.dimensions[0])}×${g(item.dimensions[1])}×${g(item.dimensions[2])} m｜位置 (${g(x)}, ${g(y)}, ${g(z)})`;
    tip.hidden = false;
    const tw = tip.offsetWidth;
    const th = tip.offsetHeight;
    const left = px + 16 + tw > rect.width ? px - tw - 12 : px + 16;
    const top = py + 16 + th > rect.height ? py - th - 12 : py + 16;
    tip.style.left = `${Math.max(4, left)}px`;
    tip.style.top = `${Math.max(4, top)}px`;
  }

  hideTip() {
    if (this.ui.tooltip) this.ui.tooltip.hidden = true;
    if (this.hoverBox && this.hoverBox.visible) {
      this.hoverBox.visible = false;
      this.requestRender();
    }
  }
}

function setBoxMatrix(matrix, item) {
  const [x, y, z] = item.position;
  const [l, w, h] = item.dimensions;
  return matrix.makeScale(l, w, h).setPosition(x + l / 2, y + w / 2, z + h / 2);
}

/**
 * 动画中某件货的位置：u < 1 时从落位上方 height 处加速下落（u 为下落进度），
 * 落地后贴着底面压缩一下再回弹（只往下压，不会顶到上面的货）。
 */
function setDropMatrix(matrix, item, u, height) {
  const [x, y, z] = item.position;
  const [l, w, h] = item.dimensions;
  let lift = 0;
  let squash = 1;
  if (u < 1) {
    lift = height * (1 - u * u);
  } else {
    const v = ((u - 1) * DROP.FALL) / DROP.SETTLE;
    if (v < 1) squash = 1 - DROP.SQUASH * Math.sin(Math.PI * v);
  }
  return matrix.makeScale(l, w, h * squash).setPosition(x + l / 2, y + w / 2, z + lift + (h * squash) / 2);
}

function pushBoxEdges(out, item) {
  const [x, y, z] = item.position;
  const [l, w, h] = item.dimensions;
  const v = [[x, y, z], [x + l, y, z], [x + l, y + w, z], [x, y + w, z],
    [x, y, z + h], [x + l, y, z + h], [x + l, y + w, z + h], [x, y + w, z + h]];
  for (const [a, b] of BOX_EDGES) out.push(...v[a], ...v[b]);
}

/**
 * 动画演示的装柜顺序：从柜子最里头（长度起点）往柜门方向，一段一段从下往上、从一侧到另一侧。
 * 底面投影有重叠的两件货，下面那件一定排在前面，所以不会有悬空先落的箱子；
 * 每件货下落的距离和时间都相同、下面的先出发，空中的货也不会穿过下面的货。
 */
export function loadingOrder(items) {
  const n = items.length;
  const EPS = 1e-6;
  const mm = (v) => Math.round(v * 1000);
  const key = items.map((it) => [mm(it.position[0]), mm(it.position[2]), mm(it.position[1])]);
  const less = (a, b) => {
    const ka = key[a];
    const kb = key[b];
    return (ka[0] - kb[0] || ka[1] - kb[1] || ka[2] - kb[2] || a - b) < 0;
  };

  // 平面网格找底面投影重叠的货物对：每对只在「重叠区左下角」所在的格子里检查一次
  let area = 0;
  for (const it of items) area += it.dimensions[0] * it.dimensions[1];
  const cell = Math.max(0.05, Math.sqrt(area / n));
  const cellOf = (v) => Math.floor(v / cell);
  const cells = new Map();
  items.forEach((it, i) => {
    const [x, y] = it.position;
    const [l, w] = it.dimensions;
    for (let cx = cellOf(x); cx <= cellOf(x + l - EPS); cx++) {
      for (let cy = cellOf(y); cy <= cellOf(y + w - EPS); cy++) {
        const k = `${cx},${cy}`;
        if (!cells.has(k)) cells.set(k, []);
        cells.get(k).push(i);
      }
    }
  });
  const after = Array.from({ length: n }, () => []);
  const before = new Int32Array(n);
  for (const [k, list] of cells) {
    if (list.length < 2) continue;
    const [cx, cy] = k.split(',').map(Number);
    for (let p = 0; p < list.length; p++) {
      const a = items[list[p]];
      for (let q = p + 1; q < list.length; q++) {
        const b = items[list[q]];
        const x0 = Math.max(a.position[0], b.position[0]);
        const y0 = Math.max(a.position[1], b.position[1]);
        if (cellOf(x0) !== cx || cellOf(y0) !== cy) continue;
        if (Math.min(a.position[0] + a.dimensions[0], b.position[0] + b.dimensions[0]) - x0 <= EPS) continue;
        if (Math.min(a.position[1] + a.dimensions[1], b.position[1] + b.dimensions[1]) - y0 <= EPS) continue;
        const [lo, hi] = a.position[2] <= b.position[2] ? [list[p], list[q]] : [list[q], list[p]];
        after[lo].push(hi);
        before[hi] += 1;
      }
    }
  }

  // 拓扑排序：在下面已经摆好的货里，按 长度位置 → 高度 → 宽度位置 取最靠前的一件
  const heap = [];
  const push = (i) => {
    heap.push(i);
    let c = heap.length - 1;
    while (c > 0) {
      const parent = (c - 1) >> 1;
      if (!less(heap[c], heap[parent])) break;
      [heap[c], heap[parent]] = [heap[parent], heap[c]];
      c = parent;
    }
  };
  const pop = () => {
    const top = heap[0];
    const last = heap.pop();
    if (heap.length) {
      heap[0] = last;
      let c = 0;
      for (;;) {
        const l = 2 * c + 1;
        const r = l + 1;
        let m = c;
        if (l < heap.length && less(heap[l], heap[m])) m = l;
        if (r < heap.length && less(heap[r], heap[m])) m = r;
        if (m === c) break;
        [heap[c], heap[m]] = [heap[m], heap[c]];
        c = m;
      }
    }
    return top;
  };
  for (let i = 0; i < n; i++) if (!before[i]) push(i);
  const order = [];
  while (heap.length) {
    const i = pop();
    order.push(items[i]);
    for (const j of after[i]) if (--before[j] === 0) push(j);
  }
  if (order.length < n) { // 数据异常（货物互相重叠）时兜底：剩下的按坐标顺序补上
    const seen = new Set(order);
    const rest = items.map((_, i) => i).filter((i) => !seen.has(items[i]));
    rest.sort((a, b) => (less(a, b) ? -1 : 1));
    for (const i of rest) order.push(items[i]);
  }
  return order;
}

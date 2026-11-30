// The Playground's 3D model viewer: three.js in a sandboxed frame.
//
// It asks its parent (the dashboard) for the model, and the dashboard posts
// back each part's STL as an ArrayBuffer -- this page fetches nothing itself:
// its CSP forbids every connection, and it is an opaque origin with no
// cookies. Only messages from window.parent are read, and only data is taken
// from them (names go in as text, never markup).
//
// Orbit, zoom and pan by mouse (left, wheel, right) and touch (one finger,
// pinch, two fingers); a reset button; each part its own colour, shown or
// hidden from the parts list; parts that overlap where they were modelled
// (printable parts all sit at the origin) are laid out side by side.
"use strict";
(function () {
  // Distinct on both the dark and the light background (Tableau 10).
  const PALETTE = ["#4e79a7", "#f28e2b", "#59a14f", "#e15759", "#76b7b2",
                   "#edc948", "#b07aa1", "#ff9da7", "#9c755f", "#bab0ac"];
  const MAX_PARTS = 64;
  const $ = id => document.getElementById(id);
  const statusEl = $("status");
  function say(msg, err) { statusEl.textContent = msg || ""; statusEl.className = err ? "err" : ""; }

  if (typeof THREE === "undefined" || !THREE.STLLoader || !THREE.OrbitControls) {
    say("The viewer's scripts did not load.", true);
    return;
  }
  let renderer;
  try {
    renderer = new THREE.WebGLRenderer({antialias: true});
  } catch (e) {
    say("This browser cannot draw 3D here (no WebGL).", true);
    return;
  }
  renderer.setPixelRatio(Math.min(window.devicePixelRatio || 1, 2));
  $("stage").appendChild(renderer.domElement);

  const scene = new THREE.Scene();
  const camera = new THREE.PerspectiveCamera(35, 1, 0.1, 10000);
  camera.up.set(0, 0, 1);                      // OpenSCAD is Z-up
  scene.add(new THREE.HemisphereLight(0xffffff, 0x444455, 0.75));
  const key = new THREE.DirectionalLight(0xffffff, 0.65);
  key.position.set(0.6, -0.4, 1);
  camera.add(key);
  scene.add(camera);

  const controls = new THREE.OrbitControls(camera, renderer.domElement);
  controls.enableDamping = true;
  controls.dampingFactor = 0.12;
  controls.screenSpacePanning = true;
  controls.addEventListener("change", () => { dirty = true; });

  let parts = [];                // {name, mesh, edges, box, color, home, spread, row}
  let spread = false, grid = null, dark = true, home = null, dirty = true;

  function size() {
    const w = window.innerWidth || 1, h = window.innerHeight || 1;
    renderer.setSize(w, h, false);
    camera.aspect = w / h;
    camera.updateProjectionMatrix();
    dirty = true;
  }
  window.addEventListener("resize", size);
  size();

  function setTheme(t) {
    dark = t !== "light";
    document.body.className = dark ? "dark" : "light";
    scene.background = new THREE.Color(dark ? 0x1c0b1e : 0xf3edf2);
    for (const p of parts) p.edges.material.color.set(dark ? 0x000000 : 0x2c0e2e);
    drawGrid();
    dirty = true;
  }

  function visible() { return parts.filter(p => p.mesh.visible); }
  function boxOf(list) {
    const b = new THREE.Box3();
    for (const p of list) b.union(new THREE.Box3().setFromObject(p.mesh));
    return b;
  }

  // Where each part sits side by side: rows (shelves) about as wide as the
  // whole is deep, each part on z = 0, a gap between.
  function arrange() {
    const sizes = parts.map(p => p.box.getSize(new THREE.Vector3()));
    const gap = Math.max(5, 0.08 * Math.max(...sizes.map(s => Math.max(s.x, s.y))));
    const area = sizes.reduce((a, s) => a + (s.x + gap) * (s.y + gap), 0);
    const rowW = Math.max(Math.sqrt(area) * 1.3, ...sizes.map(s => s.x));
    let x = 0, y = 0, rowD = 0;
    const spots = [];
    sizes.forEach((s, i) => {
      if (x > 0 && x + s.x > rowW) { x = 0; y -= rowD + gap; rowD = 0; }
      spots.push(new THREE.Vector3(x - parts[i].box.min.x, y - parts[i].box.max.y, -parts[i].box.min.z));
      x += s.x + gap;
      rowD = Math.max(rowD, s.y);
    });
    // Centred on the origin.
    const all = new THREE.Box3();
    sizes.forEach((s, i) => {
      const min = parts[i].box.min.clone().add(spots[i]);
      all.union(new THREE.Box3(min, min.clone().add(s)));
    });
    const c = all.getCenter(new THREE.Vector3());
    spots.forEach(v => { v.x -= c.x; v.y -= c.y; });
    return spots;
  }
  function overlapping() {
    for (let i = 0; i < parts.length; i++)
      for (let j = i + 1; j < parts.length; j++) {
        const a = parts[i].box, b = parts[j].box;
        const ox = Math.min(a.max.x, b.max.x) - Math.max(a.min.x, b.min.x);
        const oy = Math.min(a.max.y, b.max.y) - Math.max(a.min.y, b.min.y);
        const oz = Math.min(a.max.z, b.max.z) - Math.max(a.min.z, b.min.z);
        if (ox > 0.5 && oy > 0.5 && oz > 0.5) return true;
      }
    return false;
  }
  function placeAll() {
    for (const p of parts) {
      const at = spread ? p.spread : new THREE.Vector3();
      p.mesh.position.copy(at);
      p.edges.position.copy(at);
    }
    $("layout").textContent = spread ? "▦ Side by side" : "◫ As modelled";
    $("layout").setAttribute("aria-label", spread ? "Layout: side by side (switch to as modelled)"
                                                  : "Layout: as modelled (switch to side by side)");
    drawGrid();
    info();
  }

  function drawGrid() {
    if (grid) { scene.remove(grid); grid.geometry.dispose(); grid.material.dispose(); grid = null; }
    const vis = visible();
    if (!vis.length) return;
    const b = boxOf(vis), s = b.getSize(new THREE.Vector3()), c = b.getCenter(new THREE.Vector3());
    const extent = Math.max(s.x, s.y) * 1.4 + 20;
    const cell = extent / 10 > 100 ? 100 : extent / 10 > 10 ? 10 : 5;
    const n = Math.min(200, Math.ceil(extent / cell));
    grid = new THREE.GridHelper(n * cell, n, dark ? 0x6a4a6c : 0xb9a7b8, dark ? 0x3a2340 : 0xddd2dc);
    grid.rotation.x = Math.PI / 2;           // the XY plane: the print bed
    grid.position.set(Math.round(c.x / cell) * cell, Math.round(c.y / cell) * cell, b.min.z - 0.05);
    grid.material.transparent = true;
    grid.material.opacity = 0.8;
    scene.add(grid);
    dirty = true;
  }

  // The camera framing every shown part, from the front, right and above.
  function fit() {
    const vis = visible();
    const b = vis.length ? boxOf(vis) : boxOf(parts);
    if (b.isEmpty()) return;
    const sphere = b.getBoundingSphere(new THREE.Sphere());
    const r = Math.max(sphere.radius, 1);
    const vfov = camera.fov * Math.PI / 180;
    const hfov = 2 * Math.atan(Math.tan(vfov / 2) * camera.aspect);
    const dist = r / Math.sin(Math.min(vfov, hfov) / 2) * 1.08;
    const dir = new THREE.Vector3(0.75, -1.25, 0.9).normalize();
    camera.position.copy(sphere.center).addScaledVector(dir, dist);
    camera.near = Math.max(0.05, dist / 500);
    camera.far = dist * 20 + r * 4;
    camera.updateProjectionMatrix();
    controls.target.copy(sphere.center);
    controls.minDistance = r * 0.05;
    controls.maxDistance = dist * 8;
    controls.update();
    home = {pos: camera.position.clone(), target: controls.target.clone()};
    dirty = true;
  }

  function info() {
    const vis = visible();
    if (!vis.length) { $("dims").textContent = "Nothing shown"; return; }
    const s = boxOf(vis).getSize(new THREE.Vector3());
    const tris = vis.reduce((a, p) => a + p.triangles, 0);
    const mm = v => v >= 100 ? v.toFixed(0) : v.toFixed(1);
    $("dims").textContent = `${vis.length === parts.length ? "All" : vis.length + " of " + parts.length}`
      + ` · ${mm(s.x)} × ${mm(s.y)} × ${mm(s.z)} mm · ${tris.toLocaleString()} triangles`;
  }

  function drawList() {
    const list = $("partlist");
    while (list.firstChild) list.removeChild(list.firstChild);
    for (const p of parts) {
      const b = document.createElement("button");
      b.type = "button";
      b.className = "part";
      b.setAttribute("aria-pressed", String(p.mesh.visible));
      b.title = (p.mesh.visible ? "Hide " : "Show ") + p.name;
      const sw = document.createElement("span");
      sw.className = "sw";
      sw.style.background = p.color;
      sw.style.borderColor = p.color;
      const nm = document.createElement("span");
      nm.className = "nm";
      nm.textContent = p.name;
      const tc = document.createElement("span");
      tc.className = "tc";
      tc.textContent = p.triangles.toLocaleString();
      b.append(sw, nm, tc);
      b.addEventListener("click", () => {
        p.mesh.visible = p.edges.visible = !p.mesh.visible;
        drawList(); drawGrid(); info(); dirty = true;
      });
      list.appendChild(b);
    }
    $("partscount").textContent = parts.length === 1 ? "1 part" : parts.length + " parts";
    $("showall").hidden = parts.every(p => p.mesh.visible);
  }

  function load(list) {
    if (!Array.isArray(list) || !list.length) { say("This model has no parts.", true); return; }
    const loader = new THREE.STLLoader();
    const bad = [];
    list.slice(0, MAX_PARTS).forEach((d, i) => {
      const name = String((d && d.name) || "part " + (i + 1)).slice(0, 64);
      if (!d || !(d.data instanceof ArrayBuffer)) { bad.push(name + " (not sent)"); return; }
      let geo;
      try { geo = loader.parse(d.data); } catch (e) { bad.push(name + " (not an STL)"); return; }
      if (!geo.attributes.position || !geo.attributes.position.count) { bad.push(name + " (empty)"); return; }
      if (!geo.attributes.normal) geo.computeVertexNormals();
      geo.computeBoundingBox();
      const color = PALETTE[parts.length % PALETTE.length];
      const mesh = new THREE.Mesh(geo, new THREE.MeshStandardMaterial({
        color, roughness: 0.62, metalness: 0.04, side: THREE.DoubleSide}));
      const tris = geo.attributes.position.count / 3;
      const edges = new THREE.LineSegments(
        tris <= 300000 ? new THREE.EdgesGeometry(geo, 35) : new THREE.BufferGeometry(),
        new THREE.LineBasicMaterial({color: dark ? 0x000000 : 0x2c0e2e, transparent: true, opacity: 0.28}));
      scene.add(mesh, edges);
      parts.push({name, mesh, edges, color, triangles: tris, box: geo.boundingBox.clone()});
    });
    if (!parts.length) { say("None of the parts could be read: " + bad.join(", "), true); return; }
    const spots = arrange();
    parts.forEach((p, i) => { p.spread = spots[i]; });
    spread = parts.length > 1 && overlapping();
    say(bad.length ? "Not shown: " + bad.join(", ") : "", !!bad.length);
    if (bad.length) setTimeout(() => say(""), 6000);
    placeAll();
    drawList();
    fit();
    if (window.innerWidth <= 600 && parts.length > 3) $("parts").classList.add("closed");
    syncHead();
  }

  function syncHead() {
    $("partshead").setAttribute("aria-expanded", String(!$("parts").classList.contains("closed")));
  }
  $("partshead").addEventListener("click", () => { $("parts").classList.toggle("closed"); syncHead(); });
  $("showall").addEventListener("click", () => {
    for (const p of parts) p.mesh.visible = p.edges.visible = true;
    drawList(); drawGrid(); info(); dirty = true;
  });
  function reset() {
    if (!parts.length) return;
    fit();
  }
  $("reset").addEventListener("click", reset);
  $("layout").addEventListener("click", () => {
    if (!parts.length) return;
    spread = !spread;
    placeAll();
    fit();
  });
  window.addEventListener("keydown", e => {
    if (e.key === "r" || e.key === "R") reset();
    if (e.key === "l" || e.key === "L") $("layout").click();
  });

  (function tick() {
    requestAnimationFrame(tick);
    if (controls.update()) dirty = true;
    if (dirty) { dirty = false; renderer.render(scene, camera); }
  })();

  // The model comes from the dashboard: ask until it answers.
  let asked = 0, got = false;
  window.addEventListener("message", e => {
    if (e.source !== window.parent) return;
    const d = e.data || {};
    if (d.type === "silkworm-theme") setTheme(d.theme);
    else if (d.type === "silkworm-model" && !got) {
      got = true;
      setTheme(d.theme);
      say("Drawing…");
      setTimeout(() => load(d.parts), 0);
    } else if (d.type === "silkworm-model-error" && !got) say(String(d.error || "The model could not be loaded."), true);
  });
  setTheme(window.matchMedia && matchMedia("(prefers-color-scheme: light)").matches ? "light" : "dark");
  (function ask() {
    if (got || asked++ > 20) return;
    window.parent.postMessage({type: "silkworm-model-ready"}, "*");
    setTimeout(ask, 1500);
  })();
  $("layout").textContent = "◫ As modelled";
})();

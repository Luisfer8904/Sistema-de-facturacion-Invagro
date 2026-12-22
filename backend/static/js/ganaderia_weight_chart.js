/* Ganadería: gráfica de línea por fecha de un animal (pesos en libras o leche en litros). */
(function () {
  const NS = "http://www.w3.org/2000/svg";
  const DAY = 86400000;
  const toTime = (iso) => { const p = iso.split("-").map(Number); return Date.UTC(p[0], p[1] - 1, p[2]); };
  const two = (n) => String(n).padStart(2, "0");
  const formatDate = (t) => { const d = new Date(t); return two(d.getUTCDate()) + "/" + two(d.getUTCMonth() + 1) + "/" + d.getUTCFullYear(); };

  function make(name, attrs, parent, text) {
    const node = document.createElementNS(NS, name);
    Object.keys(attrs).forEach((key) => node.setAttribute(key, attrs[key]));
    if (text !== undefined) node.textContent = text;
    if (parent) parent.appendChild(node);
    return node;
  }

  function niceStep(range) {
    const rough = Math.max(range, 1) / 4;
    const power = Math.pow(10, Math.floor(Math.log10(rough)));
    return [1, 2, 2.5, 5, 10].map((m) => m * power).find((step) => step >= rough);
  }

  function setup(root) {
    const formatValue = (v) => v.toLocaleString("es-HN", { maximumFractionDigits: 1 }) + " " + (root.dataset.unit || "lb");
    const points = JSON.parse(root.dataset.points).map((p) => ({ t: toTime(p.fecha), v: p.valor === undefined ? p.peso : p.valor, label: p.etiqueta }));
    const plot = root.querySelector("[data-plot]");
    const tooltip = root.querySelector("[data-tooltip]");
    let active = null;

    function draw() {
      const width = plot.clientWidth;
      if (!width) return;
      const height = width < 520 ? 220 : 270;
      const box = { left: 48, right: 18, top: 26, bottom: 30 };
      plot.replaceChildren();
      const svg = make("svg", { viewBox: "0 0 " + width + " " + height, width: width, height: height, tabindex: "0", role: "img", "aria-label": root.dataset.label }, plot);

      const values = points.map((p) => p.v);
      const min = Math.min(...values), max = Math.max(...values);
      const step = niceStep(max - min || max * 0.2);
      let low = Math.max(0, Math.floor(min / step) * step), high = Math.ceil(max / step) * step;
      if (high === low) high = low + step;
      let t0 = points[0].t, t1 = points[points.length - 1].t;
      if (t0 === t1) { t0 -= DAY; t1 += DAY; }
      const x = (t) => box.left + (t - t0) / (t1 - t0) * (width - box.left - box.right);
      const y = (v) => height - box.bottom - (v - low) / (high - low) * (height - box.top - box.bottom);

      for (let tick = low; tick <= high + step / 1000; tick += step) {
        make("line", { x1: box.left, x2: width - box.right, y1: y(tick), y2: y(tick), class: "grid" }, svg);
        make("text", { x: box.left - 8, y: y(tick) + 4, "text-anchor": "end", class: "axis" }, svg, tick.toLocaleString("es-HN", { maximumFractionDigits: 1 }));
      }
      make("text", { x: box.left, y: height - 8, class: "axis" }, svg, formatDate(points[0].t));
      if (points[0].t !== points[points.length - 1].t) {
        make("text", { x: width - box.right, y: height - 8, "text-anchor": "end", class: "axis" }, svg, formatDate(points[points.length - 1].t));
      }

      const crosshair = make("line", { y1: box.top, y2: height - box.bottom, class: "crosshair", visibility: "hidden" }, svg);
      make("polyline", { points: points.map((p) => x(p.t) + "," + y(p.v)).join(" "), class: "line" }, svg);
      // Con los puntos muy juntos se deja solo la línea; el punto aparece al tocarla.
      const crowded = (width - box.left - box.right) / points.length < 16;
      const dots = points.map((p) => make("circle", { cx: x(p.t), cy: y(p.v), r: crowded ? 4 : 5, class: crowded ? "dot crowded" : "dot" }, svg));
      const last = points[points.length - 1];
      if (!crowded) make("text", { x: width - box.right, y: y(last.v) - 12, "text-anchor": "end", class: "value" }, svg, formatValue(last.v));

      function show(index) {
        active = index;
        const p = points[index], px = x(p.t);
        dots.forEach((dot, i) => dot.classList.toggle("active", i === index));
        crosshair.setAttribute("x1", px);
        crosshair.setAttribute("x2", px);
        crosshair.setAttribute("visibility", "visible");
        const strong = document.createElement("strong");
        strong.textContent = formatValue(p.v);
        const small = document.createElement("span");
        small.textContent = formatDate(p.t) + " · " + p.label;
        tooltip.replaceChildren(strong, small);
        tooltip.hidden = false;
        const left = Math.min(Math.max(px - tooltip.offsetWidth / 2, 0), width - tooltip.offsetWidth);
        const above = y(p.v) - tooltip.offsetHeight - 14;
        tooltip.style.left = left + "px";
        tooltip.style.top = (above >= 0 ? above : y(p.v) + 14) + "px";
      }
      function hide() {
        active = null;
        tooltip.hidden = true;
        crosshair.setAttribute("visibility", "hidden");
        dots.forEach((dot) => dot.classList.remove("active"));
      }
      function nearest(event) {
        const px = event.clientX - svg.getBoundingClientRect().left;
        let best = 0;
        points.forEach((p, i) => { if (Math.abs(x(p.t) - px) < Math.abs(x(points[best].t) - px)) best = i; });
        show(best);
      }
      svg.addEventListener("pointermove", nearest);
      svg.addEventListener("pointerdown", nearest);
      svg.addEventListener("pointerleave", (event) => { if (event.pointerType === "mouse") hide(); });
      svg.addEventListener("blur", hide);
      svg.addEventListener("keydown", (event) => {
        if (event.key === "Escape") return hide();
        const move = { ArrowLeft: -1, ArrowRight: 1 }[event.key];
        if (!move) return;
        event.preventDefault();
        show(active === null ? points.length - 1 : Math.min(points.length - 1, Math.max(0, active + move)));
      });
    }
    draw();
    let lastWidth = plot.clientWidth;
    window.addEventListener("resize", () => {
      if (plot.clientWidth === lastWidth) return;
      lastWidth = plot.clientWidth;
      tooltip.hidden = true;
      draw();
    });
  }
  document.querySelectorAll("[data-weight-chart]").forEach(setup);

})();

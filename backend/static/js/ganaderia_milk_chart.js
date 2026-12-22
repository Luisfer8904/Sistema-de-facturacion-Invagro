/* Ganadería: barras de leche por día o por mes. */
(function () {
  const NS = "http://www.w3.org/2000/svg";
  const format = (v) => v.toLocaleString("es-HN", { maximumFractionDigits: 1 });

  function make(name, attrs, parent, text) {
    const node = document.createElementNS(NS, name);
    Object.keys(attrs).forEach((key) => node.setAttribute(key, attrs[key]));
    if (text !== undefined) node.textContent = text;
    parent.appendChild(node);
    return node;
  }

  function niceStep(max) {
    const rough = Math.max(max, 1) / 4;
    const power = Math.pow(10, Math.floor(Math.log10(rough)));
    return [1, 2, 2.5, 5, 10].map((m) => m * power).find((step) => step >= rough);
  }

  function setup(root) {
    const points = JSON.parse(root.dataset.points);
    const average = parseFloat(root.dataset.average);
    const plot = root.querySelector("[data-plot]");
    const tooltip = root.querySelector("[data-tooltip]");
    const filled = points.map((p, i) => i).filter((i) => points[i].litros !== null);

    function draw() {
      const width = plot.clientWidth;
      if (!width || !filled.length) return;
      const height = width < 520 ? 230 : 280;
      const top = 26, bottom = 30, right = 4;
      const max = Math.max(...filled.map((i) => points[i].litros));
      const step = niceStep(max);
      const high = Math.max(step, Math.ceil(max / step) * step);
      const left = format(high).length * 7 + 14;
      const band = (width - left - right) / points.length;
      const bar = Math.max(1, Math.min(24, band - 2));
      const center = (i) => left + band * (i + 0.5);
      const y = (v) => height - bottom - v / high * (height - top - bottom);

      plot.replaceChildren();
      const svg = make("svg", { viewBox: "0 0 " + width + " " + height, width: width, height: height, tabindex: "0", role: "img", "aria-label": root.dataset.label }, plot);
      for (let tick = 0; tick <= high + step / 1000; tick += step) {
        make("line", { x1: left, x2: width - right, y1: y(tick), y2: y(tick), class: "grid" }, svg);
        make("text", { x: left - 8, y: y(tick) + 4, "text-anchor": "end", class: "axis" }, svg, format(tick));
      }
      const every = Math.ceil(points.length * 46 / (width - left - right));
      for (let i = points.length - 1; i >= 0; i -= every) {
        const nearEdge = center(i) + 18 > width;
        make("text", { x: nearEdge ? width : center(i), y: height - 8, "text-anchor": nearEdge ? "end" : "middle", class: "axis" }, svg, points[i].eje);
      }
      const bars = {};
      filled.forEach((i) => {
        const h = y(0) - y(points[i].litros), r = Math.min(4, bar / 2, h), x = center(i) - bar / 2;
        bars[i] = make("path", { class: "bar", d: "M" + x + " " + y(0) + "v" + -(h - r) + "q0 " + -r + " " + r + " " + -r + "h" + (bar - 2 * r) + "q" + r + " 0 " + r + " " + r + "v" + (h - r) + "z" }, svg);
      });
      if (!isNaN(average)) {
        make("line", { x1: left, x2: width - right, y1: y(average), y2: y(average), class: "average" }, svg);
        make("text", { x: left + 2, y: 14, class: "value" }, svg, "Promedio " + format(average) + " L");
      }

      let active = null;
      function show(i) {
        active = i;
        Object.keys(bars).forEach((key) => bars[key].classList.toggle("active", Number(key) === i));
        const p = points[i];
        const strong = document.createElement("strong");
        strong.textContent = format(p.litros) + " L";
        const lines = [p.titulo, p.detalle].filter(Boolean).map((text) => {
          const span = document.createElement("span");
          span.textContent = text;
          return span;
        });
        tooltip.replaceChildren(strong, ...lines);
        tooltip.hidden = false;
        tooltip.style.left = Math.min(Math.max(center(i) - tooltip.offsetWidth / 2, 0), width - tooltip.offsetWidth) + "px";
        tooltip.style.top = Math.max(0, y(p.litros) - tooltip.offsetHeight - 10) + "px";
      }
      function hide() {
        active = null;
        tooltip.hidden = true;
        Object.values(bars).forEach((node) => node.classList.remove("active"));
      }
      function nearest(event) {
        const px = event.clientX - svg.getBoundingClientRect().left;
        show(filled.reduce((best, i) => Math.abs(center(i) - px) < Math.abs(center(best) - px) ? i : best, filled[0]));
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
        const position = active === null ? filled.length - 1 : filled.indexOf(active) + move;
        show(filled[Math.min(filled.length - 1, Math.max(0, position))]);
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
  document.querySelectorAll("[data-milk-chart]").forEach(setup);
})();

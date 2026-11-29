import { marked } from 'https://cdn.jsdelivr.net/npm/marked@12.0.2/lib/marked.esm.js';
import DOMPurify from 'https://cdn.jsdelivr.net/npm/dompurify@3.1.6/dist/purify.es.mjs';
import mermaid from 'https://cdn.jsdelivr.net/npm/mermaid@10.9.1/dist/mermaid.esm.min.mjs';
import { esc } from './ui.js';

const dark = window.matchMedia('(prefers-color-scheme: dark)').matches;
mermaid.initialize({
  startOnLoad: false,
  securityLevel: 'strict',
  theme: 'base',
  flowchart: { curve: 'basis', padding: 14 },
  themeVariables: dark
    ? { primaryColor: '#1e3a5f', primaryBorderColor: '#60a5fa', primaryTextColor: '#e6e9ef', lineColor: '#94a3b8',
        secondaryColor: '#3b2770', tertiaryColor: '#1b1f27', background: '#1b1f27', mainBkg: '#1e3a5f',
        edgeLabelBackground: '#232833', clusterBkg: '#232833', fontFamily: 'system-ui, Segoe UI, sans-serif' }
    : { primaryColor: '#dbeafe', primaryBorderColor: '#2563eb', primaryTextColor: '#1e3a8a', lineColor: '#64748b',
        secondaryColor: '#ede9fe', tertiaryColor: '#f8fafc', edgeLabelBackground: '#ffffff', clusterBkg: '#f8fafc',
        fontFamily: 'system-ui, Segoe UI, sans-serif' },
});

let counter = 0;

/** Render Markdown (LLM output is sanitized) and turn ```mermaid blocks into diagrams. */
export async function renderMarkdown(el, md, opts = {}) {
  el.innerHTML = DOMPurify.sanitize(marked.parse(md || ''));
  for (const code of el.querySelectorAll('pre > code.language-mermaid')) {
    const wrap = document.createElement('div');
    wrap.className = 'mermaid-wrap';
    code.parentElement.replaceWith(wrap);
    await renderMermaid(wrap, code.textContent, opts);
  }
}

/* Images for documents: always the light theme, and plain SVG text labels (HTML labels inside
   <foreignObject> cannot be drawn onto a canvas). */
const EXPORT_INIT = '%%{init: ' + JSON.stringify({
  theme: 'base',
  htmlLabels: false,
  flowchart: { htmlLabels: false, curve: 'basis', padding: 14 },
  themeVariables: {
    primaryColor: '#dbeafe', primaryBorderColor: '#2563eb', primaryTextColor: '#1e3a8a', lineColor: '#64748b',
    secondaryColor: '#ede9fe', tertiaryColor: '#f8fafc', background: '#ffffff', mainBkg: '#dbeafe',
    edgeLabelBackground: '#ffffff', clusterBkg: '#f8fafc',
  },
}) + '}%%\n';

const MAX_PX = 8000;

/** Render Mermaid source to a PNG data URL (white background, 2x for print). Throws if it cannot. */
export async function mermaidToPng(src, scale = 2) {
  const id = `mmd-x-${++counter}`;
  let svg;
  try {
    ({ svg } = await mermaid.render(id, EXPORT_INIT + src));
  } finally {
    document.getElementById('d' + id)?.remove();
    document.getElementById(id)?.remove();
  }
  // Mermaid sized every label inside this page, where the app's CSS applies (e.g. `.node text` from the canvas).
  // An <img> sees none of that CSS, so mount the SVG briefly and pin each text's computed font on it;
  // otherwise labels are drawn in a different font and size than they were measured with and spill out.
  const holder = document.createElement('div');
  holder.style.cssText = 'position:absolute;left:-100000px;top:0;visibility:hidden';
  holder.innerHTML = svg;
  document.body.appendChild(holder);
  let xml, w, h;
  try {
    const root = holder.querySelector('svg');
    if (!root) throw new Error('Mermaid returned no SVG');
    for (const t of root.querySelectorAll('text, tspan')) {
      const cs = getComputedStyle(t);
      t.style.fontFamily = cs.fontFamily;
      t.style.fontSize = cs.fontSize;
      t.style.fontWeight = cs.fontWeight;
    }
    const vb = (root.getAttribute('viewBox') || '').split(/[\s,]+/).map(Number);
    [w, h] = [vb[2], vb[3]];
    if (!(w > 0 && h > 0)) { w = parseFloat(root.getAttribute('width')) || 800; h = parseFloat(root.getAttribute('height')) || 600; }
    root.setAttribute('width', w);
    root.setAttribute('height', h);
    root.style.maxWidth = 'none';
    root.style.fontFamily = getComputedStyle(root).fontFamily;
    root.setAttribute('xmlns', 'http://www.w3.org/2000/svg');
    xml = new XMLSerializer().serializeToString(root);
  } finally {
    holder.remove();
  }
  const img = await new Promise((resolve, reject) => {
    const i = new Image();
    i.onload = () => resolve(i);
    i.onerror = () => reject(new Error('The diagram SVG could not be loaded as an image'));
    i.src = 'data:image/svg+xml;charset=utf-8,' + encodeURIComponent(xml);
  });
  const k = Math.min(scale, MAX_PX / w, MAX_PX / h);
  const c = document.createElement('canvas');
  c.width = Math.max(1, Math.round(w * k));
  c.height = Math.max(1, Math.round(h * k));
  const ctx = c.getContext('2d');
  ctx.fillStyle = '#ffffff';
  ctx.fillRect(0, 0, c.width, c.height);
  ctx.drawImage(img, 0, 0, c.width, c.height);
  return c.toDataURL('image/png');
}

export async function renderMermaid(wrap, src, { onOpenInCanvas } = {}) {
  const id = `mmd-${++counter}`;
  try {
    const { svg } = await mermaid.render(id, src);
    wrap.innerHTML = svg;
  } catch (err) {
    document.getElementById('d' + id)?.remove();
    document.getElementById(id)?.remove();
    wrap.innerHTML = `<div class="mermaid-error">Diagram could not be rendered: ${esc(err.message || err)}</div><pre>${esc(src)}</pre>`;
  }
  const actions = document.createElement('div');
  actions.className = 'mermaid-actions';
  const copy = document.createElement('button');
  copy.className = 'btn small';
  copy.textContent = '📋 Copy code';
  copy.title = 'Copy the Mermaid code of this diagram';
  copy.onclick = () => navigator.clipboard.writeText(src).then(() => { copy.textContent = '✓ Copied'; setTimeout(() => { copy.textContent = '📋 Copy code'; }, 1500); });
  actions.appendChild(copy);
  if (onOpenInCanvas && /^\s*(flowchart|graph)\b/.test(src)) {
    const btn = document.createElement('button');
    btn.className = 'btn small';
    btn.textContent = '✎ Edit in canvas';
    btn.onclick = () => onOpenInCanvas(src);
    actions.appendChild(btn);
  }
  wrap.appendChild(actions);
}

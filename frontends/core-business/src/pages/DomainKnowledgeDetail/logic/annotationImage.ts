/**
 * 标注图合成：把原图 + 红框 + 编号徽标 + 图例画到 canvas，导出 PNG data URL。
 *
 * bbox 是 0–1000 千分坐标（top-left），与图片显示尺寸无关。
 */
export interface AnnotationBoxForImage {
  bbox: number[];
  rules: Array<{ ruleId: string; title: string }>;
}

export async function buildAnnotatedImage(
  imageSrc: string,
  boxes: AnnotationBoxForImage[],
): Promise<string> {
  const img = new Image();
  img.src = imageSrc;
  await img.decode();
  const W = img.naturalWidth || img.width;
  const H = img.naturalHeight || img.height;
  const pad = Math.max(12, Math.round(W * 0.012));
  const fontSize = Math.max(14, Math.round(W * 0.016));
  const lineH = Math.round(fontSize * 1.6);
  const legends = boxes.map((box, index) => (
    `${index + 1}. ${box.rules.map((rule) => `${rule.ruleId} ${rule.title}`).join(' / ')}`
  ));
  const legendH = legends.length ? pad * 2 + legends.length * lineH : 0;
  const canvas = document.createElement('canvas');
  canvas.width = W;
  canvas.height = H + legendH;
  const ctx = canvas.getContext('2d');
  if (!ctx) return imageSrc;
  ctx.drawImage(img, 0, 0, W, H);
  ctx.lineWidth = Math.max(3, Math.round(W * 0.004));
  ctx.strokeStyle = '#ef4444';
  const radius = Math.max(10, Math.round(fontSize * 0.75));
  boxes.forEach((box, index) => {
    const [x0, y0, x1, y1] = box.bbox;
    const px = (x0 / 1000) * W;
    const py = (y0 / 1000) * H;
    const pw = Math.max(((x1 - x0) / 1000) * W, 2);
    const ph = Math.max(((y1 - y0) / 1000) * H, 2);
    ctx.fillStyle = 'rgba(239,68,68,0.16)';
    ctx.fillRect(px, py, pw, ph);
    ctx.strokeRect(px, py, pw, ph);
    // 编号徽标（左上角）
    ctx.beginPath();
    ctx.arc(px, py, radius, 0, Math.PI * 2);
    ctx.fillStyle = '#ef4444';
    ctx.fill();
    ctx.fillStyle = '#ffffff';
    ctx.font = `bold ${Math.round(fontSize * 0.9)}px sans-serif`;
    ctx.textAlign = 'center';
    ctx.textBaseline = 'middle';
    ctx.fillText(String(index + 1), px, py + 1);
  });
  if (legendH) {
    ctx.fillStyle = '#ffffff';
    ctx.fillRect(0, H, W, legendH);
    ctx.fillStyle = '#111827';
    ctx.font = `${fontSize}px sans-serif`;
    ctx.textAlign = 'left';
    ctx.textBaseline = 'middle';
    legends.forEach((line, index) => {
      ctx.fillText(line, pad, H + pad + index * lineH + lineH / 2);
    });
  }
  return canvas.toDataURL('image/png');
}

export function downloadDataUrl(dataUrl: string, filename: string): void {
  const anchor = document.createElement('a');
  anchor.href = dataUrl;
  anchor.download = filename;
  document.body.appendChild(anchor);
  anchor.click();
  anchor.remove();
}

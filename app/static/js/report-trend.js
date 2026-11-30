/* P-ACAD-05: parent reports list — overall % per term (Chart.js 4).
 * Loaded only on pages that render #report-trend-data (3+ terms).
 * Data comes from app/services/report_summary.build_trend; the same
 * figures are in a visually hidden table next to the canvas. */
(() => {
  const NAVY = '#1B3A6B';
  const GOLD = '#C9962A';

  const gradeBands = (bands) => ({
    id: 'gradeBands',
    beforeDatasetsDraw(chart) {
      if (!bands.length) return;
      const { ctx, chartArea, scales: { y } } = chart;
      ctx.save();
      bands.forEach((b, i) => {
        const top = y.getPixelForValue(Math.min(100, b.max));
        const bottom = y.getPixelForValue(Math.max(0, b.min));
        ctx.fillStyle = i % 2 ? 'rgba(27, 58, 107, 0.03)' : 'rgba(27, 58, 107, 0.07)';
        ctx.fillRect(chartArea.left, top, chartArea.right - chartArea.left, bottom - top);
        if (bottom - top >= 12) {
          ctx.fillStyle = 'rgba(27, 58, 107, 0.5)';
          ctx.font = '600 10px Inter, system-ui, sans-serif';
          ctx.textAlign = 'right';
          ctx.textBaseline = 'top';
          ctx.fillText(b.grade, chartArea.right - 4, top + 2);
        }
      });
      ctx.restore();
    },
  });

  const init = () => {
    const source = document.getElementById('report-trend-data');
    const canvas = document.getElementById('report-trend-chart');
    if (!source || !canvas || typeof window.Chart === 'undefined') return;
    let data;
    try {
      data = JSON.parse(source.textContent);
    } catch {
      return;
    }
    const points = data.points || [];
    const bands = [...(data.bands || [])].sort((a, b) => a.min - b.min);

    new window.Chart(canvas, {
      type: 'line',
      data: {
        labels: points.map((p) => (p.short && p.short[0] ? p.short : p.label)),
        datasets: [{
          data: points.map((p) => p.pct),
          borderColor: NAVY,
          backgroundColor: NAVY,
          pointBackgroundColor: GOLD,
          pointBorderColor: NAVY,
          pointRadius: 4,
          pointHoverRadius: 6,
          borderWidth: 2,
          tension: 0.25,
        }],
      },
      options: {
        responsive: true,
        maintainAspectRatio: false,
        animation: false,
        layout: { padding: { top: 4, right: 4 } },
        plugins: {
          legend: { display: false },
          tooltip: {
            callbacks: {
              title: (items) => points[items[0].dataIndex].label,
              label: (item) => {
                const p = points[item.dataIndex];
                return `${p.pct}%${p.grade ? ` (${p.grade})` : ''}`;
              },
            },
          },
        },
        scales: {
          y: {
            min: 0,
            max: 100,
            ticks: { stepSize: 25, callback: (v) => `${v}%`, font: { size: 10 }, color: '#3a5f96' },
            grid: { color: 'rgba(27, 58, 107, 0.08)' },
          },
          x: {
            ticks: { font: { size: 10 }, maxRotation: 0, autoSkip: false, color: '#3a5f96' },
            grid: { display: false },
          },
        },
      },
      plugins: [gradeBands(bands)],
    });
  };

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', init);
  } else {
    init();
  }
})();

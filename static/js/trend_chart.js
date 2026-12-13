(function (global) {
    const electricalCrewHighlightPlugin = {
        id: "electricalCrewHighlight",
        beforeDatasetsDraw(chart, _args, pluginOptions) {
            const indices = (pluginOptions && pluginOptions.electricalIndices) || [];
            if (!indices.length) return;
            const { ctx, chartArea, scales } = chart;
            if (!chartArea || !scales || !scales.x) return;

            ctx.save();
            indices.forEach((idx) => {
                const x = scales.x.getPixelForValue(idx);
                if (x < chartArea.left - 2 || x > chartArea.right + 2) return;
                ctx.fillStyle = "rgba(245, 158, 11, 0.16)";
                ctx.fillRect(x - 8, chartArea.top, 16, chartArea.bottom - chartArea.top);
            });
            ctx.restore();
        },
        afterDatasetsDraw(chart, _args, pluginOptions) {
            const indices = (pluginOptions && pluginOptions.electricalIndices) || [];
            if (!indices.length) return;
            const { ctx, chartArea, scales } = chart;
            if (!chartArea || !scales || !scales.x) return;

            ctx.save();
            indices.forEach((idx) => {
                const x = scales.x.getPixelForValue(idx);
                if (x < chartArea.left - 2 || x > chartArea.right + 2) return;

                ctx.strokeStyle = "#d97706";
                ctx.lineWidth = 2;
                ctx.setLineDash([5, 4]);
                ctx.beginPath();
                ctx.moveTo(x, chartArea.top + 10);
                ctx.lineTo(x, chartArea.bottom);
                ctx.stroke();

                ctx.setLineDash([]);
                ctx.fillStyle = "#d97706";
                ctx.beginPath();
                ctx.moveTo(x, chartArea.top + 2);
                ctx.lineTo(x + 6, chartArea.top + 9);
                ctx.lineTo(x, chartArea.top + 16);
                ctx.lineTo(x - 6, chartArea.top + 9);
                ctx.closePath();
                ctx.fill();
            });
            ctx.restore();
        }
    };

    function cloneDataset(ds, singleMode) {
        return {
            label: ds.label,
            data: [...(ds.data || [])],
            borderColor: ds.borderColor,
            backgroundColor: ds.backgroundColor,
            min_limit: ds.min_limit,
            max_limit: ds.max_limit,
            unit: ds.unit,
            tension: ds.tension !== undefined ? ds.tension : 0.25,
            spanGaps: ds.spanGaps !== undefined ? ds.spanGaps : true,
            borderWidth: singleMode ? 2.6 : 2,
            pointRadius: singleMode ? 5 : 3.5,
            pointHoverRadius: singleMode ? 7 : 6
        };
    }

    function filterDatasets(payload, selectedParamId) {
        const allDatasets = payload.datasets || [];
        if (!selectedParamId || selectedParamId === "all") {
            return allDatasets.map((ds) => cloneDataset(ds, false));
        }
        const chosen = allDatasets.filter(
            (ds) =>
                String(ds.parameter_id) === String(selectedParamId) ||
                String(ds.label) === String(selectedParamId)
        );
        if (!chosen.length) {
            return [];
        }
        const ds = chosen[0];
        const result = [cloneDataset(ds, true)];
        const count = (payload.labels || []).length;
        if (count > 0 && ds.min_limit !== null && ds.min_limit !== undefined) {
            result.push({
                label: `Min Limit (${ds.min_limit}${ds.unit ? " " + ds.unit : ""})`,
                data: Array(count).fill(ds.min_limit),
                borderColor: "#d97706",
                borderDash: [6, 5],
                borderWidth: 1.8,
                pointRadius: 0,
                fill: false,
                tension: 0
            });
        }
        if (count > 0 && ds.max_limit !== null && ds.max_limit !== undefined) {
            result.push({
                label: `Max Limit (${ds.max_limit}${ds.unit ? " " + ds.unit : ""})`,
                data: Array(count).fill(ds.max_limit),
                borderColor: "#dc2626",
                borderDash: [6, 5],
                borderWidth: 1.8,
                pointRadius: 0,
                fill: false,
                tension: 0
            });
        }
        return result;
    }

    function renderTrendChart(opts) {
        const {
            canvasId,
            existingChart,
            payload,
            selectedParamId = "all",
            animate = true,
            showEquipmentInTooltip = false
        } = opts;

        if (!payload || typeof Chart === "undefined") return existingChart || null;
        const canvas = document.getElementById(canvasId);
        if (!canvas) return existingChart || null;

        if (existingChart) {
            existingChart.destroy();
        }

        const datasets = filterDatasets(payload, selectedParamId);
        const pointMeta = payload.point_meta || [];
        const electricalIndices = payload.electrical_indices || [];

        const ctx = canvas.getContext("2d");
        return new Chart(ctx, {
            type: "line",
            data: {
                labels: [...(payload.labels || [])],
                datasets
            },
            plugins: [electricalCrewHighlightPlugin],
            options: {
                responsive: true,
                maintainAspectRatio: false,
                animation: animate ? { duration: 280 } : false,
                interaction: { mode: "index", intersect: false },
                layout: {
                    padding: { top: 12, right: 10, left: 4, bottom: 4 }
                },
                plugins: {
                    electricalCrewHighlight: {
                        electricalIndices
                    },
                    legend: {
                        position: "bottom",
                        labels: {
                            boxWidth: 14,
                            padding: 14
                        }
                    },
                    tooltip: {
                        padding: 10,
                        callbacks: {
                            title(items) {
                                if (!items.length) return "";
                                const idx = items[0].dataIndex;
                                const meta = pointMeta[idx];
                                if (!meta) return (payload.labels && payload.labels[idx]) || "";
                                if (showEquipmentInTooltip && meta.equipment_name) {
                                    return `${meta.equipment_name} (${meta.tag_no}) • ${meta.logged_at}`;
                                }
                                return `Date & Time: ${meta.logged_at}`;
                            },
                            afterTitle(items) {
                                if (!items.length) return [];
                                const idx = items[0].dataIndex;
                                const meta = pointMeta[idx];
                                if (!meta) {
                                    return payload.work_notes && payload.work_notes[idx]
                                        ? [payload.work_notes[idx]]
                                        : [];
                                }
                                const lines = [];
                                if (meta.is_electrical) {
                                    lines.push("⚡ ELECTRICAL MAINTENANCE CREW ATTENDED");
                                }
                                lines.push(`Section: ${meta.section}`);
                                lines.push(`Activity: ${meta.work_type} (${meta.status})`);
                                lines.push(`Logged by: ${meta.created_by}`);
                                if (meta.description) {
                                    lines.push(`Description: ${meta.description}`);
                                }
                                return lines;
                            }
                        }
                    }
                },
                scales: {
                    x: {
                        ticks: {
                            display: false
                        },
                        grid: {
                            display: false
                        }
                    },
                    y: {
                        beginAtZero: false
                    }
                }
            }
        });
    }

    global.LakvijayaChart = {
        renderTrendChart
    };
})(window);

(function () {
    const bodyEl = document.body;
    const resultId = bodyEl.getAttribute('data-result-id') || '';

    const docTypeBadge = document.getElementById('docTypeBadge');
    const sourceBadge = document.getElementById('sourceBadge');
    const docTitle = document.getElementById('docTitle');
    const docFilename = document.getElementById('docFilename');
    const exportBtn = document.getElementById('exportBtn');
    const exportLabel = document.getElementById('exportLabel');
    const statusBanner = document.getElementById('statusBanner');
    const warningsBox = document.getElementById('warningsBox');
    const warningsList = document.getElementById('warningsList');
    const loadingState = document.getElementById('loadingState');
    const spreadsheetCard = document.getElementById('spreadsheetCard');
    const sheetTabs = document.getElementById('sheetTabs');
    const addRowBtn = document.getElementById('addRowBtn');
    const addColBtn = document.getElementById('addColBtn');
    const sheetMeta = document.getElementById('sheetMeta');
    const sheetHead = document.getElementById('sheetHead');
    const sheetBody = document.getElementById('sheetBody');
    const rawOcrDrawer = document.getElementById('rawOcrDrawer');
    const rawOcrText = document.getElementById('rawOcrText');

    const state = {
        filename: 'extracted_document',
        document_type: 'general',
        title: 'Extracted Spreadsheet',
        source: 'rule_based_fallback',
        model: null,
        warnings: [],
        sheets: [],
        raw_text: '',
        activeSheetIndex: 0,
    };

    function humanize(str) {
        return String(str || '')
            .replace(/[_\-]+/g, ' ')
            .replace(/\s+/g, ' ')
            .trim()
            .replace(/\b\w/g, c => c.toUpperCase());
    }

    function showBanner(msg, kind) {
        statusBanner.textContent = msg;
        statusBanner.className = `results-status-banner show ${kind || 'info'}`;
    }

    function hideBanner() {
        statusBanner.className = 'results-status-banner';
        statusBanner.textContent = '';
    }

    function readSessionBackup() {
        try {
            const raw = sessionStorage.getItem(`doc_extractor_result_${resultId}`);
            return raw ? JSON.parse(raw) : null;
        } catch (_) {
            return null;
        }
    }

    function normalizeClientSheet(raw) {
        const columns = Array.isArray(raw.columns) && raw.columns.length > 0
            ? raw.columns.map((c, idx) => String(c || `Column ${idx + 1}`))
            : ['Field', 'Value'];
        const colCount = columns.length;
        const rows = Array.isArray(raw.rows)
            ? raw.rows.map(r => {
                const arr = Array.isArray(r) ? r.slice(0, colCount).map(v => v == null ? '' : String(v)) : [];
                while (arr.length < colCount) arr.push('');
                return arr;
            })
            : [];
        const flags = (raw.cell_flags && typeof raw.cell_flags === 'object') ? { ...raw.cell_flags } : {};
        return {
            name: String(raw.name || 'Sheet'),
            columns,
            rows,
            cell_flags: flags,
        };
    }

    function hydrateState(payload) {
        const analysis = payload && payload.analysis ? payload.analysis : null;
        if (!analysis || !Array.isArray(analysis.sheets) || analysis.sheets.length === 0) {
            throw new Error('Result payload does not contain spreadsheet data.');
        }
        state.filename = payload.filename || analysis.title || 'extracted_document';
        state.document_type = analysis.document_type || 'general';
        state.title = analysis.title || humanize(state.document_type);
        state.source = analysis.source || 'rule_based_fallback';
        state.model = analysis.model || null;
        state.warnings = Array.isArray(analysis.warnings) ? analysis.warnings : [];
        state.sheets = analysis.sheets.map(normalizeClientSheet);
        state.raw_text = analysis.raw_text || (payload.data && payload.data.raw_text) || '';
        state.activeSheetIndex = 0;
    }

    function renderHeader() {
        docTypeBadge.textContent = humanize(state.document_type);
        if (state.source === 'gemini') {
            sourceBadge.textContent = state.model ? `Gemini AI (${state.model})` : 'Gemini AI';
            sourceBadge.className = 'engine-badge engine-gemini';
        } else {
            sourceBadge.textContent = 'Rule-based Extraction';
            sourceBadge.className = 'engine-badge engine-fallback';
        }
        docTitle.textContent = state.title;
        docFilename.textContent = state.filename ? `Source file: ${state.filename}` : '';

        if (state.warnings.length > 0) {
            warningsList.innerHTML = '';
            state.warnings.forEach(w => {
                const li = document.createElement('li');
                li.textContent = w;
                warningsList.appendChild(li);
            });
            warningsBox.hidden = false;
        } else {
            warningsBox.hidden = true;
        }

        if (state.raw_text) {
            rawOcrText.textContent = state.raw_text;
            rawOcrDrawer.hidden = false;
        } else {
            rawOcrDrawer.hidden = true;
        }
    }

    function renderTabs() {
        sheetTabs.innerHTML = '';
        state.sheets.forEach((sheet, idx) => {
            const btn = document.createElement('button');
            btn.type = 'button';
            btn.className = `sheet-tab${idx === state.activeSheetIndex ? ' active' : ''}`;
            btn.setAttribute('role', 'tab');
            btn.setAttribute('aria-selected', idx === state.activeSheetIndex ? 'true' : 'false');
            btn.textContent = sheet.name;
            btn.addEventListener('click', () => {
                state.activeSheetIndex = idx;
                renderTabs();
                renderActiveSheet();
            });
            sheetTabs.appendChild(btn);
        });
    }

    function updateMeta(sheet) {
        sheetMeta.textContent = `${sheet.rows.length} row${sheet.rows.length === 1 ? '' : 's'} × ${sheet.columns.length} column${sheet.columns.length === 1 ? '' : 's'}`;
    }

    function reindexFlagsAfterRowDelete(flags, deletedRow) {
        const next = {};
        Object.entries(flags).forEach(([coord, val]) => {
            const parts = coord.split(':');
            const r = Number(parts[0]);
            const c = Number(parts[1]);
            if (r === deletedRow) return;
            const newR = r > deletedRow ? r - 1 : r;
            next[`${newR}:${c}`] = val;
        });
        return next;
    }

    function reindexFlagsAfterColDelete(flags, deletedCol) {
        const next = {};
        Object.entries(flags).forEach(([coord, val]) => {
            const parts = coord.split(':');
            const r = Number(parts[0]);
            const c = Number(parts[1]);
            if (c === deletedCol) return;
            const newC = c > deletedCol ? c - 1 : c;
            next[`${r}:${newC}`] = val;
        });
        return next;
    }

    function classifyColumnWidth(colName, rows, cIdx) {
        const lower = String(colName || '').trim().toLowerCase();
        if (/(description|details|summary|project|experience|address|action|responsibilit|achievement|certification|note)/.test(lower)) {
            return 'col-wide';
        }
        if (/(status|qty|quantity|item no|no|date|year|duration|amount|price|total|subtotal|gst|tax|cgpa|grade|score|marks)/.test(lower)) {
            return 'col-compact';
        }
        let maxLen = lower.length;
        rows.forEach(r => {
            const v = r[cIdx];
            if (v && v.length > maxLen) maxLen = v.length;
        });
        if (maxLen > 70) return 'col-wide';
        if (maxLen <= 14) return 'col-compact';
        return 'col-medium';
    }

    function autoSizeTextarea(el) {
        el.style.height = 'auto';
        const nextHeight = Math.max(36, Math.min(260, el.scrollHeight));
        el.style.height = `${nextHeight}px`;
    }

    function renderActiveSheet() {
        const sheet = state.sheets[state.activeSheetIndex];
        if (!sheet) return;
        updateMeta(sheet);

        const colClasses = sheet.columns.map((c, idx) => classifyColumnWidth(c, sheet.rows, idx));

        // Header
        sheetHead.innerHTML = '';
        const headRow = document.createElement('tr');

        const idxTh = document.createElement('th');
        idxTh.className = 'row-index-th';
        idxTh.textContent = '#';
        headRow.appendChild(idxTh);

        sheet.columns.forEach((colName, cIdx) => {
            const th = document.createElement('th');
            th.className = colClasses[cIdx];
            const wrap = document.createElement('div');
            wrap.className = 'col-header-wrap';

            const input = document.createElement('input');
            input.type = 'text';
            input.className = 'col-header-input';
            input.value = colName;
            input.setAttribute('aria-label', `Column ${cIdx + 1} name`);
            input.addEventListener('input', () => {
                sheet.columns[cIdx] = input.value;
            });

            const delCol = document.createElement('button');
            delCol.type = 'button';
            delCol.className = 'mini-del-btn';
            delCol.title = 'Delete column';
            delCol.textContent = '×';
            delCol.disabled = sheet.columns.length <= 1;
            delCol.addEventListener('click', () => {
                if (sheet.columns.length <= 1) return;
                sheet.columns.splice(cIdx, 1);
                sheet.rows.forEach(r => r.splice(cIdx, 1));
                sheet.cell_flags = reindexFlagsAfterColDelete(sheet.cell_flags, cIdx);
                renderActiveSheet();
            });

            wrap.appendChild(input);
            wrap.appendChild(delCol);
            th.appendChild(wrap);
            headRow.appendChild(th);
        });

        const actTh = document.createElement('th');
        actTh.className = 'row-action-th';
        actTh.textContent = '';
        headRow.appendChild(actTh);
        sheetHead.appendChild(headRow);

        // Body
        sheetBody.innerHTML = '';
        if (sheet.rows.length === 0) {
            const emptyTr = document.createElement('tr');
            const emptyTd = document.createElement('td');
            emptyTd.colSpan = sheet.columns.length + 2;
            emptyTd.className = 'empty-sheet-cell';
            emptyTd.textContent = 'No rows yet. Click "+ Add Row" to add data.';
            emptyTr.appendChild(emptyTd);
            sheetBody.appendChild(emptyTr);
            return;
        }

        const textareasToSize = [];

        sheet.rows.forEach((row, rIdx) => {
            const tr = document.createElement('tr');

            const numTd = document.createElement('td');
            numTd.className = 'row-index-td';
            numTd.textContent = String(rIdx + 1);
            tr.appendChild(numTd);

            row.forEach((cellVal, cIdx) => {
                const td = document.createElement('td');
                td.className = colClasses[cIdx];
                const key = `${rIdx}:${cIdx}`;
                const flag = sheet.cell_flags[key];

                const cellWrap = document.createElement('div');
                cellWrap.className = 'cell-wrap';

                const input = document.createElement('textarea');
                input.rows = 1;
                input.className = 'cell-input';
                input.value = cellVal;
                input.placeholder = 'Missing';
                input.setAttribute('aria-label', `${sheet.columns[cIdx]} row ${rIdx + 1}`);

                let flagTag = null;
                if (flag && flag.status === 'uncertain') {
                    td.classList.add('cell-uncertain');
                    if (flag.reason) input.title = `Uncertain: ${flag.reason}`;
                    flagTag = document.createElement('span');
                    flagTag.className = 'cell-flag-tag';
                    flagTag.textContent = 'Verify';
                    flagTag.title = flag.reason || 'AI-inferred or OCR-uncertain value — please verify';
                } else if ((flag && flag.status === 'missing') || cellVal.trim() === '') {
                    td.classList.add('cell-missing');
                    if (flag && flag.reason) input.title = flag.reason;
                }

                input.addEventListener('input', () => {
                    sheet.rows[rIdx][cIdx] = input.value;
                    autoSizeTextarea(input);
                    td.classList.remove('cell-uncertain', 'cell-missing');
                    if (flagTag) {
                        flagTag.remove();
                        flagTag = null;
                    }
                    if (input.value.trim() === '') {
                        sheet.cell_flags[key] = { status: 'missing', reason: 'Empty cell' };
                        td.classList.add('cell-missing');
                        input.title = 'Empty cell';
                    } else {
                        delete sheet.cell_flags[key];
                        input.title = '';
                    }
                });

                cellWrap.appendChild(input);
                if (flagTag) cellWrap.appendChild(flagTag);
                td.appendChild(cellWrap);
                tr.appendChild(td);
                textareasToSize.push(input);
            });

            const delTd = document.createElement('td');
            delTd.className = 'row-action-td';
            const delBtn = document.createElement('button');
            delBtn.type = 'button';
            delBtn.className = 'mini-del-btn';
            delBtn.title = 'Delete row';
            delBtn.textContent = '×';
            delBtn.addEventListener('click', () => {
                sheet.rows.splice(rIdx, 1);
                sheet.cell_flags = reindexFlagsAfterRowDelete(sheet.cell_flags, rIdx);
                renderActiveSheet();
            });
            delTd.appendChild(delBtn);
            tr.appendChild(delTd);

            sheetBody.appendChild(tr);
        });

        requestAnimationFrame(() => textareasToSize.forEach(autoSizeTextarea));
    }

    addRowBtn.addEventListener('click', () => {
        const sheet = state.sheets[state.activeSheetIndex];
        if (!sheet) return;
        const newRowIdx = sheet.rows.length;
        sheet.rows.push(sheet.columns.map(() => ''));
        sheet.columns.forEach((_, cIdx) => {
            sheet.cell_flags[`${newRowIdx}:${cIdx}`] = { status: 'missing', reason: 'New empty cell' };
        });
        renderActiveSheet();
    });

    addColBtn.addEventListener('click', () => {
        const sheet = state.sheets[state.activeSheetIndex];
        if (!sheet) return;
        const newColIdx = sheet.columns.length;
        sheet.columns.push(`Column ${newColIdx + 1}`);
        sheet.rows.forEach((row, rIdx) => {
            row.push('');
            sheet.cell_flags[`${rIdx}:${newColIdx}`] = { status: 'missing', reason: 'New empty cell' };
        });
        renderActiveSheet();
    });

    exportBtn.addEventListener('click', async () => {
        hideBanner();
        exportBtn.disabled = true;
        exportLabel.textContent = 'Generating…';
        try {
            const payload = {
                filename: state.filename,
                document_type: state.document_type,
                title: state.title,
                sheets: state.sheets.map(s => ({
                    name: s.name,
                    columns: s.columns.map((c, idx) => String(c || '').trim() || `Column ${idx + 1}`),
                    rows: s.rows,
                    cell_flags: s.cell_flags,
                })),
            };

            const response = await fetch('/api/export/excel', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify(payload),
            });

            if (!response.ok) {
                let errMsg = `Export failed (${response.status})`;
                try {
                    const errData = await response.json();
                    if (errData && errData.error) errMsg = errData.error;
                } catch (_) {
                    // Non-JSON response
                }
                throw new Error(errMsg);
            }

            const blob = await response.blob();
            const disposition = response.headers.get('Content-Disposition') || '';
            const match = disposition.match(/filename="?([^";]+)"?/i);
            const downloadName = match ? match[1] : 'extracted_document.xlsx';

            const url = URL.createObjectURL(blob);
            const link = document.createElement('a');
            link.href = url;
            link.download = downloadName;
            document.body.appendChild(link);
            link.click();
            link.remove();
            setTimeout(() => URL.revokeObjectURL(url), 1000);

            showBanner(`Downloaded ${downloadName} with your latest edits.`, 'success');
        } catch (err) {
            showBanner(err.message || 'Could not export Excel workbook.', 'error');
        } finally {
            exportBtn.disabled = false;
            exportLabel.textContent = 'Download Excel (.xlsx)';
        }
    });

    async function init() {
        if (!resultId) {
            loadingState.hidden = true;
            showBanner('Missing result ID. Please upload a document first.', 'error');
            return;
        }

        let payload = null;
        try {
            const response = await fetch(`/api/results/${encodeURIComponent(resultId)}`, {
                cache: 'no-store',
            });
            if (response.ok) {
                payload = await response.json();
            } else {
                payload = readSessionBackup();
            }
        } catch (_) {
            payload = readSessionBackup();
        }

        loadingState.hidden = true;

        if (!payload) {
            showBanner('This result has expired or could not be found. Please upload your document again.', 'error');
            return;
        }

        try {
            hydrateState(payload);
            renderHeader();
            renderTabs();
            spreadsheetCard.hidden = false;
            renderActiveSheet();
            exportBtn.disabled = false;
        } catch (err) {
            showBanner(err.message || 'Failed to render extracted spreadsheet.', 'error');
        }
    }

    init();
})();

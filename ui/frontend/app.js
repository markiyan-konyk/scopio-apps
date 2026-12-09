        const $ = id => document.getElementById(id);
        const messageDiv = $('message');
        const statusEl = $('status');
        const mobileStatus = $('mobileStatus');
        const msg = t => { messageDiv.textContent = t; };
        // The running frame size: it changes with the sensor mode, and overlays and the scale use it.
        let NATIVE_W = 640, NATIVE_H = 480;

        async function request(path, options = {}) {
            const response = await fetch(path, { cache: 'no-store', ...options });
            if (response.ok) return response;
            // 401 = the session expired (the UI server restarted): go and log in.
            if (response.status === 401) { location.href = '/login'; throw new Error('Session expired'); }
            // Unwrap {"error": ...} once, so every caller shows the reason.
            const body = await response.text();
            let detail = body;
            try { detail = JSON.parse(body).error || body; } catch (_) {}
            throw new Error(detail || response.statusText);
        }
        const postJSON = (path, body) => request(path, {
            method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body)
        });

        // ===== Splash =====
        // Hide after DOM ready, not 'load': the MJPEG <img> never finishes loading.
        (function hideSplash() {
            const go = () => setTimeout(() => $('splash').classList.add('hidden'), 1200);
            if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', go);
            else go();
        })();

        // ============================================================
        //  Movement (continuous press-and-hold)
        // ============================================================
        const HOLD_MS = 110;
        const pHeld = new Set(), kHeld = new Set();
        let holdTimer = null, moveInFlight = false;
        const unionHas = dir => pHeld.has(dir) || kHeld.has(dir);

        async function sendMove(dir) {
            if (moveInFlight) return;
            moveInFlight = true;
            try { await request('/move/' + dir); msg(''); }
            catch (e) { msg(e.message); }
            finally { moveInFlight = false; }
        }
        function tick() { const dir = [...pHeld, ...kHeld][0]; if (dir) sendMove(dir); }
        function refreshTimer() {
            const any = pHeld.size + kHeld.size > 0;
            if (any && !holdTimer) holdTimer = setInterval(tick, HOLD_MS);
            if (!any && holdTimer) { clearInterval(holdTimer); holdTimer = null; }
        }
        function setDirActive(dir, on) {
            document.querySelectorAll('[data-move="' + dir + '"]').forEach(b => b.classList.toggle('active', on));
        }
        function holdStart(set, dir) { if (set.has(dir)) return; set.add(dir); setDirActive(dir, true); sendMove(dir); refreshTimer(); }
        function holdStop(set, dir) { if (!set.has(dir)) return; set.delete(dir); if (!unionHas(dir)) setDirActive(dir, false); refreshTimer(); }

        document.querySelectorAll('[data-move]').forEach(btn => {
            const dir = btn.dataset.move;
            btn.addEventListener('pointerdown', e => {
                e.preventDefault();
                if (btn.setPointerCapture) { try { btn.setPointerCapture(e.pointerId); } catch (_) {} }
                holdStart(pHeld, dir);
            });
            const stop = () => holdStop(pHeld, dir);
            btn.addEventListener('pointerup', stop);
            btn.addEventListener('pointercancel', stop);
        });
        window.addEventListener('pointerup', () => { [...pHeld].forEach(d => holdStop(pHeld, d)); });
        // A key held across a focus loss never gets its keyup: release every held direction.
        function releaseAll() { [...pHeld].forEach(d => holdStop(pHeld, d)); [...kHeld].forEach(d => holdStop(kHeld, d)); }
        window.addEventListener('blur', releaseAll);
        document.addEventListener('visibilitychange', () => { if (document.hidden) releaseAll(); });

        const keyMap = { ArrowUp: 'up', ArrowDown: 'down', ArrowLeft: 'left', ArrowRight: 'right', PageUp: 'page_up', PageDown: 'page_down' };
        document.addEventListener('keydown', e => {
            if (e.key === 'Escape') { $('calibModal').classList.remove('show'); cancelTool(); return; }
            if (e.target.tagName === 'INPUT' || e.target.closest?.('#tempProgramDialog')) return;
            const dir = keyMap[e.key];
            if (!dir) return;
            e.preventDefault();
            if (e.repeat) return;
            holdStart(kHeld, dir);
        });
        document.addEventListener('keyup', e => { const dir = keyMap[e.key]; if (dir) holdStop(kHeld, dir); });

        // ============================================================
        //  Step size
        // ============================================================
        document.querySelectorAll('.step-arrow').forEach(btn => {
            btn.addEventListener('click', async () => {
                try {
                    const r = await request('/adjust/' + btn.dataset.step + '/' + btn.dataset.dir);
                    $(btn.dataset.step + '_value').value = await r.text();
                } catch (e) { msg(e.message); }
            });
        });
        document.querySelectorAll('.step-box').forEach(box => {
            box.addEventListener('change', async () => {
                let v = Math.max(1, parseInt(box.value || '1', 10));
                box.value = v;
                try { const r = await request('/set_step/' + box.dataset.axis + '/' + v); box.value = await r.text(); }
                catch (e) { msg(e.message); }
            });
        });

        // ============================================================
        //  Polarizer
        // ============================================================
        const polarizerRefresh = $('polarizerRefresh');
        const polarizerControls = $('polarizerControls');
        const polarizerStatus = $('polarizerStatus');
        const polarizerReadout = $('polarizerReadout');
        const polarizerTarget = $('polarizerTarget');
        const polarizerAuto = $('polarizerAuto');
        const polarizerStop = $('polarizerStop');
        const polarizerManual = $('polarizerManual');
        const polarizerClearReferences = $('polarizerClearReferences');
        let polarizerBusy = false, polarizerManualAvailable = false;
        const curvePanel = $('polarizerCurvePanel');
        const curveCanvas = $('polarizerCurvePlot');
        const curveStatus = $('polarizerCurveStatus');
        const curveOpen = $('polarizerCurveOpen');
        let curveData = null, curveTimer, curveRequest = 0, trackingCurve = false;

        function drawPolarizerCurve() {
            if (curvePanel.hidden) return;
            const samples = curveData?.samples || [];
            const box = curveCanvas.getBoundingClientRect();
            const width = box.width, height = box.height;
            const ratio = window.devicePixelRatio || 1;
            curveCanvas.width = Math.round(width * ratio);
            curveCanvas.height = Math.round(height * ratio);
            const ctx = curveCanvas.getContext('2d');
            ctx.scale(ratio, ratio);
            if (!samples.length || width < 100 || height < 70) return;

            const styles = getComputedStyle(curvePanel);
            const intensityColor = styles.getPropertyValue('--accent-bright').trim();
            const adcColor = getComputedStyle($('polarizerCurveAdc')).color;
            const grid = styles.getPropertyValue('--line').trim();
            const muted = styles.getPropertyValue('--muted').trim();
            const timeMax = Math.max(1, samples.at(-1).elapsed_s);
            const volts = samples.some(sample => Number.isFinite(sample.adc_voltage_v));
            const adcKey = volts ? 'adc_voltage_v' : 'adc_counts';
            const adcValues = samples.map(sample => sample[adcKey]).filter(Number.isFinite);
            const adcMin = Math.min(0, ...adcValues);
            const adcMax = Math.max(volts ? 3.3 : 1, ...adcValues);
            const left = 36, right = width - 54, top = 9, bottom = height - 34;
            const x = elapsed => left + elapsed / timeMax * (right - left);
            const y = fraction => bottom - fraction * (bottom - top);

            ctx.font = '11px monospace';
            ctx.textBaseline = 'middle';
            for (let tick = 0; tick <= 4; tick++) {
                const fraction = tick / 4;
                const row = y(fraction);
                ctx.strokeStyle = grid;
                ctx.beginPath();
                ctx.moveTo(left, row);
                ctx.lineTo(right, row);
                ctx.stroke();
                ctx.textAlign = 'right';
                ctx.fillStyle = intensityColor;
                ctx.fillText(Math.round(255 * fraction), left - 5, row);
                ctx.textAlign = 'left';
                ctx.fillStyle = adcColor;
                ctx.fillText((adcMin + fraction * (adcMax - adcMin)).toFixed(volts ? 2 : 0), right + 5, row);
                ctx.textAlign = 'center';
                ctx.fillStyle = muted;
                ctx.fillText((timeMax * fraction).toFixed(timeMax < 10 ? 1 : 0), x(timeMax * fraction), bottom + 11);
            }
            ctx.fillText('Elapsed time (s)', (left + right) / 2, height - 7);

            function drawSeries(key, color, dash, min, max) {
                ctx.strokeStyle = color;
                ctx.lineWidth = 2;
                ctx.setLineDash(dash);
                ctx.beginPath();
                let connected = false;
                for (const sample of samples) {
                    const value = sample[key];
                    if (!Number.isFinite(value)) {
                        connected = false;
                        continue;
                    }
                    const sx = x(sample.elapsed_s), sy = y((value - min) / (max - min));
                    if (!connected || sample.segment_start) {
                        ctx.moveTo(sx, sy);
                        ctx.lineTo(sx + 0.1, sy);
                    } else ctx.lineTo(sx, sy);
                    connected = true;
                }
                ctx.stroke();
                ctx.setLineDash([]);
            }
            drawSeries('intensity', intensityColor, [], 0, 255);
            drawSeries(adcKey, adcColor, [5, 4], adcMin, adcMax);
        }

        function paintPolarizerCurve(data) {
            curveData = data;
            const latest = data.samples.at(-1);
            $('polarizerCurveIntensity').textContent = latest
                ? `Camera intensity ${latest.intensity.toFixed(1)}` : 'Camera intensity';
            $('polarizerCurveAdc').textContent = !latest ? 'ADC voltage (V)' : Number.isFinite(latest.adc_voltage_v)
                ? `ADC voltage ${latest.adc_voltage_v.toFixed(3)} V` : `ADC ${latest.adc_counts} counts (scale unavailable)`;
            const timestamp = data.started_at ? new Date(data.started_at).toLocaleString() : '';
            const parts = [data.state === 'running' ? 'Live' : timestamp,
                           data.message, data.storage_error].filter(Boolean);
            const message = parts.join(' · ');
            if (curveStatus.textContent !== message) curveStatus.textContent = message;
            drawPolarizerCurve();
        }

        async function refreshPolarizerCurve() {
            if (curvePanel.hidden) return;
            clearTimeout(curveTimer);
            const requestId = ++curveRequest;
            try {
                const data = await (await request('/polarizer/curve')).json();
                if (requestId === curveRequest) paintPolarizerCurve(data);
            } catch (error) {
                if (requestId === curveRequest) curveStatus.textContent = error.message;
            } finally {
                if (requestId === curveRequest && !curvePanel.hidden &&
                    (trackingCurve || curveData?.state === 'running')) {
                    curveTimer = setTimeout(refreshPolarizerCurve, 1000);
                }
            }
        }

        function showPolarizerCurve() {
            curvePanel.hidden = false;
            curveOpen.setAttribute('aria-expanded', 'true');
            if (!curveData) curveStatus.textContent = 'Loading calibration curve…';
            drawPolarizerCurve();
            refreshPolarizerCurve();
        }

        curveOpen.addEventListener('click', () => {
            showPolarizerCurve();
            curvePanel.scrollIntoView({block: 'nearest'});
        });
        $('polarizerCurveHide').addEventListener('click', () => {
            curvePanel.hidden = true;
            curveOpen.setAttribute('aria-expanded', 'false');
            curveRequest++;
            clearTimeout(curveTimer);
            curveOpen.focus();
        });
        window.addEventListener('resize', drawPolarizerCurve);

        function paintPolarizerReferences(data) {
            polarizerManualAvailable = Array.isArray(data.reference_angles_deg);
            const captures = new Map((data.reference_angles_deg || []).map(
                (angle, index) => [angle, data.reference_adc_counts[index]]));
            [0, 90, 180].forEach(angle => {
                $('polarizerAdc' + angle).textContent = `ADC ${captures.get(angle) ?? '—'}`;
            });
            polarizerClearReferences.disabled = captures.size === 0;
        }

        async function followPolarizerSweep(data) {
            polarizerStop.hidden = false;
            while (data.calibrating) {
                polarizerStatus.textContent = data.message;
                await new Promise(resolve => setTimeout(resolve, 1000));
                data = await (await postJSON('/polarizer/control', {operation: 'calibration_status'})).json();
            }
            return data.message;
        }

        async function runPolarizer(command, pending, complete) {
            if (polarizerBusy) return;
            polarizerBusy = true;
            polarizerRefresh.disabled = true;
            polarizerAuto.disabled = true;
            polarizerControls.disabled = true;
            polarizerManual.disabled = true;
            polarizerStatus.textContent = pending;
            let watching = command?.operation === 'calibrate' || command?.operation === 'zero';
            if (watching) {
                trackingCurve = true;
                showPolarizerCurve();
            }
            try {
                const response = command
                    ? await postJSON('/polarizer/control', command)
                    : await request('/polarizer/control');
                let data = await response.json();
                if (data.calibrating) {
                    if (!watching) {
                        watching = true;
                        trackingCurve = true;
                        showPolarizerCurve();
                    }
                    complete = await followPolarizerSweep(data);
                    data = await (await request('/polarizer/control')).json();
                }
                polarizerAuto.disabled = false;
                paintPolarizerReferences(data);
                if (!Number.isFinite(data.calibrated_deg)) {
                    polarizerReadout.textContent = `ADC ${data.adc_counts}`;
                    polarizerStatus.textContent = data.message || 'Capture the three angles or run Auto-calibrate.';
                    return;
                }
                const position = data.zeroed ? `${data.angle_deg.toFixed(2)}°` :
                    `${data.calibrated_deg.toFixed(2)}° along calibrated arc (reference unset)`;
                polarizerReadout.textContent = `${position} | ADC ${data.adc_counts}`;
                polarizerTarget.disabled = !data.zeroed;
                $('polarizerMove').disabled = !data.zeroed;
                polarizerControls.disabled = false;
                polarizerStatus.textContent = complete || (data.message === 'ok' ? '' : data.message);
            } catch (error) {
                polarizerReadout.textContent = '';
                polarizerStatus.textContent = error.message;
            } finally {
                polarizerBusy = false;
                if (watching) {
                    trackingCurve = false;
                    refreshPolarizerCurve();
                }
                polarizerStop.hidden = true;
                polarizerManual.disabled = !polarizerManualAvailable;
                polarizerRefresh.disabled = false;
            }
        }

        polarizerAuto.addEventListener('click', () => {
            runPolarizer({operation: 'calibrate'}, 'Starting optical calibration…', '');
        });
        polarizerStop.addEventListener('click', async () => {
            polarizerStop.disabled = true;
            try {
                const response = await postJSON('/polarizer/control', {operation: 'cancel_calibration'});
                polarizerStatus.textContent = (await response.json()).message;
            } catch (error) {
                polarizerStatus.textContent = error.message;
            } finally {
                polarizerStop.disabled = false;
            }
        });
        const readPolarizer = () => runPolarizer(null, 'Reading polarizer…', '');
        polarizerRefresh.addEventListener('click', readPolarizer);
        document.querySelectorAll('[data-polarizer-step]').forEach(button => {
            button.addEventListener('click', () => {
                const step = $('polarizerMotorStep');
                if (!step.reportValidity()) return;
                runPolarizer({operation: 'jog_steps', motor_steps: Number(button.dataset.polarizerStep) * step.valueAsNumber},
                             'Jogging motor…', 'Motor jog complete.');
            });
        });
        document.querySelectorAll('[data-polarizer-reference]').forEach(button => {
            button.addEventListener('click', () => {
                const angle = Number(button.dataset.polarizerReference);
                runPolarizer({operation: 'set_reference', angle_deg: angle}, `Capturing ${angle}°…`, '');
            });
        });
        polarizerClearReferences.addEventListener('click', () => {
            runPolarizer({operation: 'clear_references'}, 'Clearing captures…', '');
        });
        document.querySelectorAll('[data-polarizer-jog]').forEach(button => {
            button.addEventListener('click', () => {
                const step = $('polarizerJogStep');
                if (!step.reportValidity()) return;
                runPolarizer({operation: 'jog', angle_deg: Number(button.dataset.polarizerJog) * step.valueAsNumber},
                             'Jogging polarizer…', 'Jog complete.');
            });
        });
        $('polarizerMoveForm').addEventListener('submit', event => {
            event.preventDefault();
            runPolarizer({operation: 'move', angle_deg: polarizerTarget.valueAsNumber},
                         'Moving polarizer…', 'Angle reached.');
        });
        $('polarizerZeroForm').addEventListener('submit', event => {
            event.preventDefault();
            const start = $('polarizerScanStart').valueAsNumber;
            const end = $('polarizerScanEnd').valueAsNumber;
            if (end - start < 20 || end - start > 180) {
                polarizerStatus.textContent = 'Enter an increasing scan interval spanning 20° to 180°.';
                return;
            }
            runPolarizer({operation: 'zero', start_deg: start, end_deg: end},
                         'Scanning for optical zero…', 'Optical zero set.');
        });
        readPolarizer();

        // ============================================================
        //  Recording length (h / m / s + infinite)
        // ============================================================
        const durH = $('durH'), durM = $('durM'), durS = $('durS'), infiniteBtn = $('infiniteBtn');
        let infinite = false;
        const totalSeconds = () => Math.max(0,
            (parseInt(durH.value || 0, 10)) * 3600 + (parseInt(durM.value || 0, 10)) * 60 + (parseInt(durS.value || 0, 10)));
        async function pushDuration() {
            // null = until stopped; a finite length is at least 1 s.
            const value = infinite ? null : Math.max(1, totalSeconds());
            try { await postJSON('/set_recording_setting', { setting: 'duration', value }); }
            catch (e) { msg(e.message); }
        }
        [durH, durM, durS].forEach(b => b.addEventListener('change', () => {
            if (infinite) { infinite = false; infiniteBtn.classList.remove('active'); }
            [durH, durM, durS].forEach(x => x.disabled = false);
            pushDuration();
        }));
        infiniteBtn.addEventListener('click', () => {
            infinite = !infinite;
            infiniteBtn.classList.toggle('active', infinite);
            [durH, durM, durS].forEach(x => x.disabled = infinite);
            pushDuration();
        });

        // ============================================================
        //  Recording control + timer
        // ============================================================
        const recordBtn = $('recordBtn'), mobileRecordBtn = $('mobileRecordBtn');
        let isRecording = false, recRemaining = null, recStartObserved = 0;

        function fmtTime(total) {
            total = Math.max(0, Math.floor(total));
            const h = Math.floor(total / 3600), m = Math.floor((total % 3600) / 60), s = total % 60;
            const pad = n => String(n).padStart(2, '0');
            return h > 0 ? `${h}:${pad(m)}:${pad(s)}` : `${m}:${pad(s)}`;
        }
        function renderTimer() {
            let text = '';
            if (isRecording) text = (recRemaining == null) ? '∞ ' + fmtTime((Date.now() - recStartObserved) / 1000) : fmtTime(recRemaining);
            $('recTimer').textContent = text;
            $('mobileRecTimer').textContent = text;
        }
        function renderRecordState() {
            [recordBtn, mobileRecordBtn].forEach(b => b && b.classList.toggle('recording', isRecording));
            recordBtn.querySelector('.rec-label').textContent = isRecording ? 'Stop Recording' : 'Record';
            if (mobileRecordBtn) mobileRecordBtn.querySelector('.rec-label').textContent = isRecording ? 'Stop' : 'Record';
            renderTimer();
        }
        function enterRecordingUI(remaining) { isRecording = true; recRemaining = (remaining === undefined ? null : remaining); recStartObserved = Date.now(); renderRecordState(); }
        function exitRecordingUI(text) { isRecording = false; recRemaining = null; renderRecordState(); if (text) msg(text); }
        async function toggleRecording() {
            if (isRecording) {
                let saved = '';
                // Resolves once the file is closed, so the button never flips back to "Stop".
                try { saved = (await (await request('/stop_recording', { method: 'POST' })).json()).filename || ''; }
                catch (e) { msg('Stop failed: ' + e.message); }
                exitRecordingUI(saved ? 'Saved ' + saved : 'Recording stopped.');
                return;
            }
            try {
                const d = await (await postJSON('/start_recording', {})).json();
                enterRecordingUI(d.duration === undefined ? null : d.duration);
                msg('Recording → ' + d.path);
            } catch (e) { msg('Recording failed: ' + e.message); }
        }
        recordBtn.addEventListener('click', toggleRecording);
        if (mobileRecordBtn) mobileRecordBtn.addEventListener('click', toggleRecording);

        setInterval(() => { if (!isRecording) return; if (recRemaining != null) recRemaining = Math.max(0, recRemaining - 1); renderTimer(); }, 1000);
        async function pollRecording() {
            try {
                const d = await (await request('/recording_status')).json();
                if (d.recording && !isRecording) enterRecordingUI(d.remaining == null ? null : d.remaining);
                else if (d.recording && isRecording) { if (d.remaining != null) recRemaining = d.remaining; }
                else if (!d.recording && isRecording) exitRecordingUI('Recording saved.');
            } catch (e) {}
        }
        setInterval(pollRecording, 2000); pollRecording();

        // ============================================================
        //  Calibration (autofocus / white balance)
        // ============================================================
        const autofocusBtn = $('autofocusBtn'), whiteBalanceBtn = $('whiteBalanceBtn');
        const calibrateCameraBtn = $('calibrateCameraBtn');
        const manualCamera = $('manualCamera'), manualFields = $('manualCameraFields');
        const flatFieldBtn = $('flatFieldBtn');
        const cameraInputs = Array.from(manualFields.querySelectorAll('input'));
        const calibrationButtons = [autofocusBtn, whiteBalanceBtn, calibrateCameraBtn];
        const showCameraStatus = text => { $('cameraJobStatus').textContent = text; };
        let cameraBusy = false, manualReady = false, manualLoading = false;
        const lastCameraValues = {};

        function updateCameraControls() {
            calibrationButtons.forEach(control => { control.disabled = cameraBusy; });
            manualFields.disabled = cameraBusy || manualLoading || !manualReady;
        }

        async function refreshManualCamera() {
            if (manualLoading) return;
            manualLoading = true;
            updateCameraControls();
            try {
                const values = await (await request('/camera/controls')).json();
                cameraInputs.forEach(input => {
                    lastCameraValues[input.name] = values[input.name];
                    input.value = values[input.name] ?? '';
                });
                manualReady = true;
            } catch (e) {
                manualReady = false;
                showCameraStatus('Could not read camera settings: ' + e.message);
            } finally {
                manualLoading = false;
                updateCameraControls();
            }
        }

        manualCamera.addEventListener('toggle', () => {
            if (manualCamera.open && !cameraBusy) refreshManualCamera();
        });
        async function applyManualCamera() {
            const settings = {};
            cameraInputs.forEach(input => {
                if (input.valueAsNumber !== lastCameraValues[input.name]) {
                    settings[input.name] = input.valueAsNumber;
                }
            });
            if (Object.keys(settings).length) {
                await postJSON('/camera/controls', settings);
                Object.assign(lastCameraValues, settings);
            }
        }

        $('manualCameraForm').addEventListener('submit', async event => {
            event.preventDefault();
            cameraBusy = true;
            updateCameraControls();
            try {
                await applyManualCamera();
                showCameraStatus('Camera settings applied.');
            } catch (e) {
                showCameraStatus('Could not apply camera settings: ' + e.message);
            } finally {
                cameraBusy = false;
                updateCameraControls();
            }
        });
        // Resolves with how the job ended ({label, ok, message}), or null on timeout.
        async function waitForCalibration(timeoutSec = 120) {
            for (let i = 0; i < timeoutSec; i++) {
                await new Promise(r => setTimeout(r, 1000));
                try {
                    const d = await (await request('/calibration_status')).json();
                    if (!d.running) return d.last;
                } catch (e) {}
            }
            return null;
        }
        async function runCalibration(endpoint, button, label, options) {
            cameraBusy = true;
            updateCameraControls();
            button.classList.add('busy');
            showCameraStatus(label + ' started…');
            try {
                if (options) await postJSON(endpoint, options);
                else await request(endpoint, { method: 'POST' });
                const last = await waitForCalibration();
                if (!last) showCameraStatus(label + ' is taking unusually long — check the server log.');
                else showCameraStatus(last.ok ? `${label} complete: ${last.message}.` : `${label} failed: ${last.message}`);
                if (last?.ok && manualCamera.open) await refreshManualCamera();
            } catch (e) { showCameraStatus(label + ' failed: ' + e.message); }
            finally {
                cameraBusy = false;
                updateCameraControls();
                button.classList.remove('busy');
            }
        }
        autofocusBtn.addEventListener('click', () => runCalibration('/autofocus', autofocusBtn, 'Autofocus'));
        whiteBalanceBtn.addEventListener('click', () => runCalibration('/white_balance', whiteBalanceBtn, 'White balance'));
        calibrateCameraBtn.addEventListener('click', () => {
            if (window.confirm('Prepare a uniformly illuminated blank field, then start camera calibration.')) {
                runCalibration('/camera/calibrate', calibrateCameraBtn, 'Full auto-calibration', { auto_expose: true });
            }
        });

        flatFieldBtn.addEventListener('click', () => {
            if ($('manualCameraForm').reportValidity() &&
                window.confirm('Prepare a uniformly illuminated blank field. Use the manual exposure for flat-field calibration?')) {
                const fields = $('manualCameraForm').elements;
                runCalibration('/camera/calibrate', flatFieldBtn, 'Flat-field calibration', {
                    exposure: fields.exposure.valueAsNumber,
                    analogue_gain: fields.analogue_gain.valueAsNumber,
                });
            }
        });

        // ============================================================
        //  Telemetry HUD (position + real fps)
        // ============================================================
        async function pollTelemetry() {
            try {
                const d = await (await request('/telemetry')).json();
                // null = the stage has not reported; "0" would read as a position.
                const show = v => (v === null || v === undefined) ? '—' : v;
                $('posX').textContent = show(d.position.x);
                $('posY').textContent = show(d.position.y);
                $('posZ').textContent = show(d.position.z);
            } catch (e) {}
        }
        setInterval(pollTelemetry, 1000); pollTelemetry();

        async function refreshStatus() {
            try {
                const d = await (await request('/status')).json();
                // The microscope first, then the stage: a bad key must not read as a stage fault.
                const ok = d.scope_reachable && d.controller_connected;
                const txt = !d.scope_reachable ? 'Microscope unreachable'
                          : d.controller_connected ? 'Controller online' : 'Stage unavailable';
                statusEl.textContent = txt; statusEl.className = 'status ' + (ok ? 'ok' : 'bad');
                statusEl.title = d.scope_error || '';
                if (mobileStatus) mobileStatus.textContent = txt;
            } catch (e) {
                statusEl.textContent = 'Offline'; statusEl.className = 'status bad';
                if (mobileStatus) mobileStatus.textContent = 'Offline';
            }
        }
        refreshStatus(); setInterval(refreshStatus, 5000);

        // ============================================================
        //  Where clips are saved (on the machine running this UI)
        // ============================================================
        const destPath = $('destPath'), destHost = $('destHost'), destSetBtn = $('destSetBtn');
        const destSection = document.querySelector('.dest-section');

        function paintDest(d) {
            if (document.activeElement !== destPath) destPath.value = d.path || '';
            destHost.textContent = d.host ? 'on ' + d.host : '';
            destSection.classList.add('saved');
            setTimeout(() => destSection.classList.remove('saved'), 1200);
        }
        async function setDest() {
            destSetBtn.disabled = true;
            try {
                const d = await (await postJSON('/recordings/dir', { path: destPath.value })).json();
                if (d.error) throw new Error(d.error);
                paintDest(d);
                msg('Clips will be saved to ' + d.path);
            } catch (e) { msg('Folder not usable: ' + e.message); }
            finally { destSetBtn.disabled = false; }
        }
        destSetBtn.addEventListener('click', setDest);
        destPath.addEventListener('keydown', e => { if (e.key === 'Enter') setDest(); });
        request('/recordings/dir').then(r => r.json()).then(paintDest).catch(() => {});

        // ============================================================
        //  Calibration + Measure tools (overlay on the video)
        // ============================================================
        const videoFrame = $('videoFrame'), overlay = $('overlay'), octx = overlay.getContext('2d');
        const streamImg = $('stream'), toolBanner = $('toolBanner');
        const calibrateBtn = $('calibrateBtn'), measureBtn = $('measureBtn');
        const scaleReadout = $('scaleReadout'), measureResult = $('measureResult');
        let calibration = { um_per_px: null, um_per_px_width: 0, um_per_px_window: 0 };
        // Sensor pixels across the frame; the scale depends on NATIVE_WINDOW / NATIVE_W.
        let NATIVE_WINDOW = 0;
        let tool = null;            // 'calibrate' | 'measure' | 'review' | null
        let points = [];            // native-pixel coords {x,y}
        let frozenCanvas = null;

        function contentRect() {
            const w = overlay.width, h = overlay.height;
            const scale = Math.min(w / NATIVE_W, h / NATIVE_H);
            const cw = NATIVE_W * scale, ch = NATIVE_H * scale;
            return { scale, ox: (w - cw) / 2, oy: (h - ch) / 2, cw, ch };
        }
        function resizeOverlay() {
            overlay.width = overlay.clientWidth;
            overlay.height = overlay.clientHeight;
            drawOverlay();
        }
        if (window.ResizeObserver) new ResizeObserver(resizeOverlay).observe(videoFrame);
        window.addEventListener('resize', resizeOverlay);

        function toNative(rect, x, y) {
            return { x: Math.max(0, Math.min(NATIVE_W, (x - rect.ox) / rect.scale)),
                     y: Math.max(0, Math.min(NATIVE_H, (y - rect.oy) / rect.scale)) };
        }
        const toDisp = (rect, p) => ({ x: rect.ox + p.x * rect.scale, y: rect.oy + p.y * rect.scale });
        const distPx = (a, b) => Math.hypot(a.x - b.x, a.y - b.y);

        function niceNumber(x) {
            const exp = Math.floor(Math.log10(x)), f = x / Math.pow(10, exp);
            const nf = f < 1.5 ? 1 : f < 3.5 ? 2 : f < 7.5 ? 5 : 10;
            return nf * Math.pow(10, exp);
        }
        // um/px of the running frame, by window/width like convert_um_per_px(); missing data -> unconverted.
        function umPerPx() {
            if (!calibration.um_per_px) return null;
            const calW = calibration.um_per_px_width, calWin = calibration.um_per_px_window;
            if (!calW || !calWin || !NATIVE_W || !NATIVE_WINDOW) return calibration.um_per_px;
            return calibration.um_per_px * (NATIVE_WINDOW / NATIVE_W) / (calWin / calW);
        }
        // One drawing path for the letterboxed overlay and, at 1:1, the screenshot.
        function drawScaleBar(ctx, rect) {
            const upp = umPerPx();
            const targetDisp = rect.cw * 0.18;
            const targetUm = (targetDisp / rect.scale) * upp;
            const um = niceNumber(targetUm);
            const dispLen = (um / upp) * rect.scale;
            const x0 = rect.ox + 16, y0 = rect.oy + rect.ch - 18;
            ctx.strokeStyle = '#fff'; ctx.fillStyle = '#fff'; ctx.lineWidth = 3;
            ctx.beginPath();
            ctx.moveTo(x0, y0); ctx.lineTo(x0 + dispLen, y0);
            ctx.moveTo(x0, y0 - 6); ctx.lineTo(x0, y0 + 6);
            ctx.moveTo(x0 + dispLen, y0 - 6); ctx.lineTo(x0 + dispLen, y0 + 6);
            ctx.stroke();
            const label = um >= 1000 ? (um / 1000) + ' mm' : um + ' µm';
            ctx.font = '600 13px Inter, sans-serif'; ctx.textAlign = 'center';
            ctx.lineWidth = 3; ctx.strokeStyle = 'rgba(0,0,0,.6)';
            ctx.strokeText(label, x0 + dispLen / 2, y0 - 10);
            ctx.fillText(label, x0 + dispLen / 2, y0 - 10);
        }
        function drawMeasure(ctx, rect) {
            const pts = points.map(p => toDisp(rect, p));
            ctx.fillStyle = '#6ee7b7'; ctx.strokeStyle = '#6ee7b7'; ctx.lineWidth = 2;
            pts.forEach(p => { ctx.beginPath(); ctx.arc(p.x, p.y, 5, 0, 7); ctx.fill(); });
            if (pts.length === 2) {
                ctx.beginPath(); ctx.moveTo(pts[0].x, pts[0].y); ctx.lineTo(pts[1].x, pts[1].y); ctx.stroke();
            }
        }
        function drawAnnotations(ctx, rect) {
            if (umPerPx()) drawScaleBar(ctx, rect);
            if (points.length) drawMeasure(ctx, rect);
        }
        function drawOverlay() {
            octx.clearRect(0, 0, overlay.width, overlay.height);
            const rect = contentRect();
            if (frozenCanvas) {
                octx.drawImage(frozenCanvas, rect.ox, rect.oy, rect.cw, rect.ch);
                octx.fillStyle = 'rgba(6,14,10,.28)';
                octx.fillRect(rect.ox, rect.oy, rect.cw, rect.ch);
            }
            drawAnnotations(octx, rect);
        }

        // The frame the operator sees (held or live), as a canvas: measuring and screenshots use it.
        function currentFrame() {
            const src = held ? heldCanvas : streamImg;
            const c = document.createElement('canvas');
            c.width = NATIVE_W; c.height = NATIVE_H;
            try { c.getContext('2d').drawImage(src, 0, 0, NATIVE_W, NATIVE_H); }
            catch (e) { return null; }
            return c;
        }
        function freezeFrame() { frozenCanvas = currentFrame(); }
        function setBanner(text) { toolBanner.textContent = text; toolBanner.classList.toggle('show', !!text); }

        function startTool(which) {
            cancelTool();
            tool = which; points = [];
            freezeFrame();
            overlay.classList.add('active');
            (which === 'calibrate' ? calibrateBtn : measureBtn).classList.add('armed');
            setBanner(which === 'calibrate' ? 'Calibration: click two points a known distance apart'
                                            : 'Measure: click two points');
            drawOverlay();
        }
        function cancelTool() {
            if (!tool) return;
            tool = null; points = []; frozenCanvas = null;
            overlay.classList.remove('active');
            calibrateBtn.classList.remove('armed'); measureBtn.classList.remove('armed');
            setBanner('');
            drawOverlay();
        }

        overlay.addEventListener('pointerdown', e => {
            if (!tool) return;
            if (tool === 'review') { cancelTool(); return; }
            const r = overlay.getBoundingClientRect();
            const rect = contentRect();
            points.push(toNative(rect, e.clientX - r.left, e.clientY - r.top));
            drawOverlay();
            if (points.length === 2) finishTwoPoints();
        });

        function finishTwoPoints() {
            const px = distPx(points[0], points[1]);
            if (tool === 'calibrate') {
                pendingCalibPx = px;
                $('calibUm').value = '';
                $('calibModal').classList.add('show');
                $('calibUm').focus();
            } else {
                let txt = `${px.toFixed(1)} px`;
                const upp = umPerPx();
                if (upp) {
                    const um = px * upp;
                    txt += um >= 1000 ? ` · ${(um / 1000).toFixed(3)} mm` : ` · ${um.toFixed(2)} µm`;
                } else {
                    txt += ' · (not calibrated)';
                }
                measureResult.textContent = txt;
                setBanner(txt + '  — click video to dismiss');
                tool = 'review';
            }
        }

        // Calibration distance modal
        let pendingCalibPx = 0;
        const calibModal = $('calibModal');
        $('calibCancel').addEventListener('click', () => { calibModal.classList.remove('show'); cancelTool(); });
        $('calibSave').addEventListener('click', async () => {
            const um = parseFloat($('calibUm').value);
            if (!(um > 0)) { $('calibUm').focus(); return; }
            try {
                // The width and window travel with the scale, or it is unconvertible.
                const rec = await (await postJSON('/set_calibration',
                    { pixels: pendingCalibPx, micrometres: um,
                      width: NATIVE_W, window: NATIVE_WINDOW })).json();
                if (rec.error) throw new Error(rec.error);
                calibration = rec;
                updateScaleReadout();
                msg('Calibration saved.');
            } catch (e) { msg('Calibration failed: ' + e.message); }
            calibModal.classList.remove('show');
            cancelTool();
        });
        $('calibUm').addEventListener('keydown', e => { if (e.key === 'Enter') $('calibSave').click(); });

        function updateScaleReadout() {
            const upp = umPerPx();
            scaleReadout.textContent = upp
                ? `Scale: ${upp.toFixed(4)} µm/px  at ${NATIVE_W}×${NATIVE_H}`
                : 'Not calibrated';
            drawOverlay();
        }

        // Setting the scale works on a still and leaves a running recording alone.
        calibrateBtn.addEventListener('click', () => {
            if (tool === 'calibrate') { cancelTool(); return; }
            startTool('calibrate');
        });
        measureBtn.addEventListener('click', () => { tool === 'measure' || tool === 'review' ? cancelTool() : startTool('measure'); });

        async function loadCalibration() {
            try { calibration = await (await request('/get_calibration')).json(); } catch (e) {}
            updateScaleReadout();
        }
        streamImg.addEventListener('load', resizeOverlay);
        loadCalibration();
        resizeOverlay();

        // ============================================================
        //  Freeze / screenshot
        // ============================================================
        // Freeze holds the view only: the stream and any recording carry on.
        const freezeBtn = $('freezeBtn'), shotBtn = $('shotBtn');
        const heldCanvas = $('heldFrame'), heldCtx = heldCanvas.getContext('2d');
        let held = false;

        function setHeld(on) {
            if (on) {
                heldCanvas.width = NATIVE_W; heldCanvas.height = NATIVE_H;
                try { heldCtx.drawImage(streamImg, 0, 0, NATIVE_W, NATIVE_H); }
                catch (e) { msg('No frame to freeze yet.'); return; }
            }
            held = on;
            heldCanvas.classList.toggle('show', held);
            freezeBtn.classList.toggle('armed', held);
            freezeBtn.textContent = held ? 'Live' : 'Freeze';
            setBanner(held ? 'Frame held — press Live to resume' : '');
        }
        freezeBtn.addEventListener('click', () => setHeld(!held));

        shotBtn.addEventListener('click', async () => {
            const frame = currentFrame();
            if (!frame) { msg('No frame to save yet.'); return; }
            // Burn the annotations in, drawn fresh at 1:1 (stretching the overlay would add its letterbox).
            drawAnnotations(frame.getContext('2d'),
                            { scale: 1, ox: 0, oy: 0, cw: NATIVE_W, ch: NATIVE_H });
            shotBtn.disabled = true;
            try {
                const blob = await new Promise(r => frame.toBlob(r, 'image/jpeg', 0.95));
                const d = await (await request('/screenshot', {
                    method: 'POST', headers: { 'Content-Type': 'image/jpeg' }, body: blob
                })).json();
                msg('Saved ' + d.filename);
            } catch (e) { msg('Screenshot failed: ' + e.message); }
            finally { shotBtn.disabled = false; }
        });

        // ============================================================
        //  Sensor mode (resolution vs frame rate)
        // ============================================================
        const modeReadout = $('modeReadout'), modeSelect = $('sensorMode');
        let lastMode = null;

        function modeLabel(name, spec) {
            const label = { detail: 'Detail', fast: 'Fast' }[name];
            const size = spec.size?.join('\u00d7');
            const resolution = label && size ? ' (' + size + ')' : '';
            const fps = spec.fps ? ' \u00b7 ' + spec.fps + ' fps' : '';
            const field = spec.full_fov === false ? ' \u00b7 cropped'
                : spec.full_fov === true ? ' \u00b7 full field' : '';
            return (label || size || name) + resolution + fps + field;
        }

        function paintMode(d) {
            lastMode = d;
            const modes = Object.entries(d.modes || {});
            modeSelect.replaceChildren(...modes.map(([name, spec]) =>
                new Option(modeLabel(name, spec), name)));
            if (!modes.length) modeSelect.add(new Option('No sensor modes available', ''));
            if (modes.some(([name]) => name === d.mode)) modeSelect.value = d.mode;
            else if (modes.length) modeSelect.selectedIndex = -1;
            modeSelect.disabled = !modes.length;
            if (d.width) {
                // Keep annotations and the scale aligned with the new stream geometry.
                NATIVE_W = d.width; NATIVE_H = d.height;
                NATIVE_WINDOW = d.window || 0;
                resizeOverlay(); updateScaleReadout();
            }
            modeReadout.textContent = d.width
                ? d.width + '\u00d7' + d.height + (d.framerate ? ' \u00b7 ' + d.framerate + ' fps' : '')
                : '\u2014';
        }

        modeSelect.addEventListener('change', async () => {
            const mode = modeSelect.value;
            modeSelect.disabled = true;
            msg('Switching sensor mode...');
            try {
                paintMode(await (await postJSON('/camera/mode', { mode })).json());
                msg('Sensor mode: ' + modeSelect.selectedOptions[0]?.textContent);
            } catch (e) {
                paintMode(lastMode);
                msg('Mode switch failed: ' + e.message);
            }
        });
        request('/camera/mode').then(r => r.json()).then(paintMode).catch(() => {
            modeSelect.options[0].textContent = 'Sensor modes unavailable';
        });

        // ============================================================
        //  Galvo laser  (X = CH1, Y = CH2)
        // ============================================================
        // Sliders only stage a value (the AWG's buffer is tiny); Update Galvo sends one sequenced move.
        const galvoX = $('galvoX'), galvoY = $('galvoY');
        const galvoXVal = $('galvoXVal'), galvoYVal = $('galvoYVal');
        const galvoUpdateBtn = $('galvoUpdateBtn'), galvoReadout = $('galvoReadout');
        const galvoSection = document.querySelector('.galvo-section'), galvoStatusEl = $('galvoStatus');
        let galvoConnected = false;
        // A staged, unsent value: polling must not overwrite it.
        let galvoStaged = false;

        const clampGalvo = v => { v = parseFloat(v); return isFinite(v) ? Math.max(-5, Math.min(5, v)) : 0; };
        function stageGalvo(slider, box, v) { v = clampGalvo(v); slider.value = v; box.value = v.toFixed(2); }

        // Slider drag -> update the paired number box only (no network traffic).
        galvoX.addEventListener('input', () => { galvoXVal.value = clampGalvo(galvoX.value).toFixed(2); galvoStaged = true; });
        galvoY.addEventListener('input', () => { galvoYVal.value = clampGalvo(galvoY.value).toFixed(2); galvoStaged = true; });
        galvoXVal.addEventListener('change', () => { stageGalvo(galvoX, galvoXVal, galvoXVal.value); galvoStaged = true; });
        galvoYVal.addEventListener('change', () => { stageGalvo(galvoY, galvoYVal, galvoYVal.value); galvoStaged = true; });

        function setGalvoStatus(connected) {
            galvoConnected = !!connected;
            galvoSection.classList.toggle('disabled', !galvoConnected);
            galvoUpdateBtn.disabled = !galvoConnected;
            galvoStatusEl.textContent = galvoConnected ? 'Galvo online' : 'Galvo offline';
            galvoStatusEl.className = 'galvo-status ' + (galvoConnected ? 'on' : 'off');
        }

        galvoUpdateBtn.addEventListener('click', async () => {
            if (!galvoConnected) { msg('Galvo offline'); return; }
            const x = clampGalvo(galvoX.value), y = clampGalvo(galvoY.value);
            galvoUpdateBtn.disabled = true;
            try {
                const d = await (await postJSON('/galvo/update', { x, y })).json();
                if (d.error) throw new Error(d.error);
                setGalvoStatus(d.connected);
                galvoStaged = false;          // sent: polling owns the controls again
                paintGalvoPosition(d.x, d.y);
                // One axis at a time, only what changed (see /galvo/update).
                const moved = (d.moved || []).map(a => a.toUpperCase()).join(' then ');
                const relay = (d.range_switched || []).length
                    ? ' — crossed ±2 V (relay switch) on ' + d.range_switched.join(', ').toUpperCase() : '';
                msg(moved ? `Galvo moved ${moved}${relay}.` : 'Galvo already there.');
            } catch (e) { msg('Galvo update failed: ' + e.message); }
            finally { galvoUpdateBtn.disabled = !galvoConnected; }
        });

        function paintGalvoPosition(x, y) {
            stageGalvo(galvoX, galvoXVal, x);
            stageGalvo(galvoY, galvoYVal, y);
            galvoReadout.textContent = `CH1 ${clampGalvo(x).toFixed(2)} V · CH2 ${clampGalvo(y).toFixed(2)} V`;
        }

        async function pollGalvo() {
            try {
                const d = await (await request('/galvo/status')).json();
                setGalvoStatus(d.connected);
                // Show where the mirrors really are, including other clients' moves.
                if (!galvoStaged && d.x != null) paintGalvoPosition(d.x, d.y);
            } catch (e) { setGalvoStatus(false); }
        }
        setInterval(pollGalvo, 3000); pollGalvo();

        // ============================================================
        //  GPIO laser relay
        // ============================================================
        const laserToggleBtn = $('laserToggleBtn'), laserNote = $('laserNote');
        const laserState = laserToggleBtn.querySelector('.laser-state');
        let laserOn = false, laserAvailable = false, laserBusy = false;

        function paintLaser() {
            laserToggleBtn.disabled = !laserAvailable || laserBusy;
            laserToggleBtn.classList.toggle('on', laserOn);
            laserState.textContent = laserOn ? 'ON' : 'OFF';
            laserToggleBtn.setAttribute('aria-pressed', laserOn ? 'true' : 'false');
            laserToggleBtn.title = laserAvailable ? 'Switch the laser relay'
                : 'Laser relay offline — this is the last state it reported';
            // Offline is UNKNOWN, not off: say so rather than showing a calm OFF.
            laserNote.textContent = !laserAvailable
                ? (laserOn ? 'Relay offline — assume LIVE' : 'Relay offline')
                : (laserOn ? 'Relay energised' : 'Relay open');
            laserNote.classList.toggle('armed', laserOn);
        }

        // Never poll over a toggle in flight: it could repaint the pre-toggle state.
        async function pollLaser() {
            if (laserBusy) return;
            try {
                const d = await (await request('/relay/status')).json();
                laserAvailable = !!d.available; laserOn = !!d.on;
            }
            // laserOn is deliberately left alone: unreachable is unknown, not off.
            catch (e) { laserAvailable = false; }
            paintLaser();
        }

        laserToggleBtn.addEventListener('click', async () => {
            if (!laserAvailable || laserBusy) return;
            laserBusy = true; paintLaser();
            try {
                const d = await (await postJSON('/relay/set', { on: !laserOn })).json();
                laserAvailable = !!d.available; laserOn = !!d.on;
                msg(laserOn ? 'Laser switched ON.' : 'Laser switched OFF.');
            }
            // No re-read: the 2 s poll resyncs; until then the last known state shows.
            catch (e) { msg('Laser control failed: ' + e.message); }
            finally { laserBusy = false; paintLaser(); }
        });

        setInterval(pollLaser, 2000); pollLaser();

        // ============================================================
        //  Sample temperature  (Wavelength TC10 LAB)
        // ============================================================
        // Setpoint and Enable are separate commands, like the instrument; readings are cached telemetry.
        const tempRead = $('tempRead'), tempSet = $('tempSet'), tempEnableBtn = $('tempEnableBtn');
        const tempSection = document.querySelector('.temp-section');
        let tempConnected = false, tempOn = false, tempEditing = false, tempUnit = 'C';
        let tempFaults = [];
        const tempDialog = $('tempProgramDialog'), tempSteps = $('tempProgramSteps');
        const tempForm = $('tempProgramForm'), tempAddStep = $('tempAddStep');
        const tempHistory = [], historyMs = 5 * 60 * 1000;
        let program = null, programPending = false, programVersion = 0;
        let programPollError = '', programActionError = '';
        let lastSample = null, chartUnit = '', draftUnit = null;
        const unitLabel = unit => ['C', 'F'].includes(unit) ? '°' + unit : unit;
        const canProgram = unit => ['C', 'K', 'F'].includes(unit);

        // Don't fight the operator: while the box has focus, polling leaves it alone.
        tempSet.addEventListener('focus', () => { tempEditing = true; });
        tempSet.addEventListener('blur', () => { tempEditing = false; });

        function paintTemp(d) {
            tempConnected = !!d.connected;
            tempOn = !!d.output;
            const t = d.temperature, unit = d.units || 'C';
            // Built from nodes, not innerHTML: `units` is instrument data.
            const unitEl = document.createElement('i');
            unitEl.textContent = unitLabel(unit);
            tempRead.replaceChildren(t === null || t === undefined ? '—' : t.toFixed(2), unitEl);
            tempUnit = unit;
            // grey = idle, amber = driving, green = in tolerance, red = offline/fault
            const faults = tempFaults = d.faults || [];
            let cls = 'fault';
            if (tempConnected && !faults.length) cls = !tempOn ? 'off' : (d.in_tolerance ? 'stable' : 'on');
            tempRead.className = 'temp-read ' + cls;
            tempRead.title = !tempConnected ? 'Temperature controller offline'
                           : faults.length ? 'Fault: ' + faults.join(', ')
                           : 'Measured sample temperature';

            tempEnableBtn.classList.toggle('on', tempOn && tempConnected);
            tempEnableBtn.textContent = tempOn ? 'Enabled' : 'Enable';
            tempSection.classList.toggle('disabled', !tempConnected);
            if (!tempEditing && d.setpoint !== null && d.setpoint !== undefined)
                tempSet.value = d.setpoint.toFixed(1);
            if (tempConnected && draftUnit === null && canProgram(tempUnit)) {
                draftUnit = tempUnit;
                labelTempSteps();
            }
            paintProgram();
        }

        tempSet.addEventListener('change', async () => {
            const v = parseFloat(tempSet.value);
            if (tempSet.disabled || !Number.isFinite(v)) return;
            try {
                const d = await (await postJSON('/temperature/set', { setpoint: v })).json();
                if (d.error) throw new Error(d.error);
                paintTemp(d);
                msg(`Setpoint ${v.toFixed(1)} °${tempUnit}.` + (tempOn ? '' : ' Press Enable to drive it.'));
            } catch (e) { msg('Setpoint failed: ' + e.message); }
        });

        tempEnableBtn.addEventListener('click', async () => {
            if (tempEnableBtn.disabled) return;
            const want = !tempOn;
            tempEnableBtn.disabled = true;
            try {
                const d = await (await postJSON('/temperature/output', { on: want })).json();
                if (d.error) throw new Error(d.error);
                paintTemp(d);
                msg(want ? 'TEC output enabled.' : 'TEC output disabled.');
            } catch (e) { msg('TEC switch failed: ' + e.message); }
            finally { paintProgram(); }
        });

        function paintProgram() {
            const running = program?.state === 'running';
            const locked = programPending || running;
            tempSet.disabled = tempEnableBtn.disabled = !tempConnected || locked;
            $('tempRun').disabled = locked || !program || program.state === 'unsupported' ||
                Boolean(programPollError) || !tempConnected || !tempOn || Boolean(tempFaults.length) ||
                !draftUnit || draftUnit !== tempUnit || !tempSteps.children.length;
            $('tempStop').disabled = programPending || !running;
            tempAddStep.disabled = tempSteps.children.length >= 100;
            const download = $('tempDownload');
            download.hidden = !program?.run_id || locked;
            if (!download.hidden) download.href = '/temperature/recordings/' + encodeURIComponent(program.run_id);
            const state = { running: 'Running', completed: 'Completed', stopped: 'Stopped', failed: 'Failed' };
            const status = program?.run_id
                ? `${state[program.state]} · Step ${program.step} of ${program.steps}`
                : program?.state === 'unsupported' ? 'Update the Pi backend to run temperature programs.'
                : tempConnected && !tempOn ? 'Enable TEC output in the Temperature panel before running.' : '';
            $('tempProgramStatus').textContent = status;
            $('tempProgramError').textContent = programActionError || programPollError || program?.error ||
                (tempConnected && tempFaults.length ? 'Controller fault: ' + tempFaults.join(', ') : '') ||
                (tempConnected && draftUnit && draftUnit !== tempUnit
                    ? 'Controller units changed. Remove the existing steps and enter new targets.' : '');
        }

        function labelTempSteps() {
            const unit = draftUnit ? unitLabel(draftUnit) : 'degrees';
            Array.from(tempSteps.children).forEach((row, index) => {
                row.querySelector('legend').textContent = 'Step ' + (index + 1);
                row.querySelector('.temp-target-label').textContent = `Target (${unit})`;
                row.querySelector('.temp-amount-label').textContent =
                    row.querySelector('[name="kind"]').value === 'hold' ? 'Duration (s)' : `Rate (${unit}/min)`;
            });
        }

        function addTempStep() {
            if (!tempSteps.children.length && tempConnected && canProgram(tempUnit)) draftUnit = tempUnit;
            const row = $('tempStepTemplate').content.firstElementChild.cloneNode(true);
            row.querySelector('select').addEventListener('change', labelTempSteps);
            row.querySelector('button').addEventListener('click', () => {
                row.remove();
                if (!tempSteps.children.length) draftUnit = null;
                labelTempSteps();
                paintProgram();
                tempAddStep.focus();
            });
            tempSteps.append(row);
            labelTempSteps();
            paintProgram();
        }

        async function programCommand(path, body) {
            programVersion += 1;
            programPending = true;
            programActionError = '';
            paintProgram();
            try { program = await (await postJSON(path, body)).json(); }
            catch (e) { programActionError = e.message; }
            finally {
                programPending = false;
                paintProgram();
            }
        }

        tempForm.addEventListener('submit', event => {
            event.preventDefault();
            if ($('tempRun').disabled) return;
            const steps = Array.from(tempSteps.children, row => {
                const kind = row.querySelector('[name="kind"]').value;
                const target = row.querySelector('[name="target"]').valueAsNumber;
                const amount = row.querySelector('[name="amount"]').valueAsNumber;
                return { kind, target, [kind === 'hold' ? 'duration_s' : 'rate']: amount };
            });
            programCommand('/temperature/program', { steps, units: draftUnit });
        });
        $('tempStop').addEventListener('click', () => programCommand('/temperature/program/stop', {}));
        tempAddStep.addEventListener('click', addTempStep);
        addTempStep();

        function drawTempPlot(canvas, field, unit, now) {
            const { width, height } = canvas.getBoundingClientRect();
            const pixelRatio = window.devicePixelRatio || 1;
            canvas.width = Math.round(width * pixelRatio);
            canvas.height = Math.round(height * pixelRatio);
            const ctx = canvas.getContext('2d');
            ctx.scale(pixelRatio, pixelRatio);
            const values = tempHistory.map(point => point[field]).filter(Number.isFinite);
            ctx.font = '11px system-ui';
            ctx.fillStyle = '#a2b9ac';
            if (!values.length) {
                ctx.fillText('Waiting for readings', 6, 16);
                return;
            }
            const min = Math.min(...values), max = Math.max(...values);
            const margin = Math.max((max - min) * 0.10, 0.01);
            const low = min - margin, high = max + margin;
            const left = 68, bottom = height - 21, right = width - 12;
            ctx.strokeStyle = '#375146';
            ctx.beginPath();
            ctx.moveTo(left, 12);
            ctx.lineTo(left, bottom);
            ctx.lineTo(right, bottom);
            ctx.stroke();
            ctx.fillText(high.toFixed(2) + ' ' + unit, 2, 16);
            ctx.fillText(low.toFixed(2) + ' ' + unit, 2, bottom);
            ctx.fillText('−5 min', left, height - 5);
            ctx.fillText('Now', right - 23, height - 5);
            ctx.strokeStyle = ctx.fillStyle = '#6ee7b7';
            ctx.lineWidth = 1.5;
            ctx.beginPath();
            let continuous = false;
            for (const sample of tempHistory) {
                if (!Number.isFinite(sample[field])) {
                    continuous = false;
                    continue;
                }
                const x = right - (now - sample.time) / historyMs * (right - left);
                const y = bottom - (sample[field] - low) / (high - low) * (bottom - 12);
                if (continuous) ctx.lineTo(x, y);
                else {
                    ctx.moveTo(x, y);
                    ctx.fillRect(x - 1, y - 1, 2, 2);
                }
                continuous = true;
            }
            ctx.stroke();
        }

        function repaintTempPlots() {
            if (!tempDialog.open) return;
            const now = performance.now();
            while (tempHistory.length && tempHistory[0].time < now - historyMs) tempHistory.shift();
            drawTempPlot($('tempPlot'), 'temperature', unitLabel(chartUnit), now);
            drawTempPlot($('tecPlot'), 'current', 'A', now);
        }

        function sampleTemp(d) {
            const now = performance.now();
            if (d.connected && chartUnit !== d.units) {
                tempHistory.length = 0;
                chartUnit = d.units;
            }
            if (d.connected && d.sample !== lastSample) {
                tempHistory.push({ time: now, temperature: d.temperature, current: d.current });
                lastSample = d.sample;
            }
            if (!d.connected && (tempHistory.at(-1)?.temperature != null || tempHistory.at(-1)?.current != null))
                tempHistory.push({ time: now, temperature: null, current: null });
            while (tempHistory.length && tempHistory[0].time < now - historyMs) tempHistory.shift();
            $('tempPlotValue').textContent = Number.isFinite(d.temperature)
                ? d.temperature.toFixed(2) + ' ' + unitLabel(d.units) : '—';
            $('tecPlotValue').textContent = Number.isFinite(d.current) ? d.current.toFixed(3) + ' A' : '—';
            repaintTempPlots();
        }

        $('tempProgramOpen').addEventListener('click', () => {
            tempDialog.showModal();
            repaintTempPlots();
        });
        window.addEventListener('resize', repaintTempPlots);

        async function pollTemp() {
            let data;
            try { data = await (await request('/temperature/status')).json(); }
            catch (e) { data = { connected: false }; }
            paintTemp(data);
            sampleTemp(data);
            setTimeout(pollTemp, 1000);
        }
        async function pollTempProgram() {
            if (!programPending) {
                const version = programVersion;
                try {
                    const status = await (await request('/temperature/program')).json();
                    if (version === programVersion) {
                        program = status;
                        programPollError = '';
                    }
                } catch (e) {
                    if (version === programVersion) programPollError = e.message;
                }
                paintProgram();
            }
            setTimeout(pollTempProgram, 2000);
        }
        pollTemp();
        pollTempProgram();

        // ============================================================
        //  Mobile mode
        // ============================================================
        $('mobileToggle').addEventListener('click', () => {
            document.body.classList.add('mobile-mode');
            const el = document.documentElement;
            if (el.requestFullscreen) el.requestFullscreen().catch(() => {});
            if (screen.orientation && screen.orientation.lock) screen.orientation.lock('landscape').catch(() => {});
        });
        $('mobileExit').addEventListener('click', () => {
            document.body.classList.remove('mobile-mode');
            if (document.fullscreenElement && document.exitFullscreen) document.exitFullscreen().catch(() => {});
            if (screen.orientation && screen.orientation.unlock) { try { screen.orientation.unlock(); } catch (_) {} }
        });

# AGENTS.md — Live Scam Detection Integration & Maintenance Guide

This repository is a derivative of **SW Call Recorder** (2020, Java, Android SDK 29) being adapted into a **live scam call detection app** using a **server-side `faster-whisper` transcription + custom scam detection backend**. This document records the recommended client → server streaming architecture, every Android & server component required, and the maintenance updates needed to modernize the 2020 codebase.

---

## 1. Architectural Decision: Raw PCM Tee → Server-Side `faster-whisper` & Scam Model

**Keep the live audio tee *before* encoding/saving on Android, and run both `faster-whisper` and the custom scam detection model on the server.**

Do **not** wait for `.aac`/`.wav` files to finish saving, and do **not** run transcription or network I/O synchronously inside `RecordingThreadAac` / `RecordingThreadWav`.

```text
[Android Client]
AudioRecord (44.1 kHz, 16-bit PCM, mono/stereo)
   │
   ├──► [Existing Path] MediaCodec AAC / temp PCM → WAV encoder → saved file (optional)
   │
   └──► [New Live Tee] Non-blocking bounded ring buffer (copy bytes[0..length])
           │
           ▼
        Audio Streamer Worker Thread (dedicated thread, never blocks AudioRecord)
           │  • Downmix stereo → mono
           │  • Resample 44.1 kHz → 16 kHz (int16 PCM)
           │  • Optional: compress to Opus (~24–32 kbps) for cellular bandwidth savings
           │  • Stream binary frames over WSS (TLS 1.2+) to backend
           ▼
[Backend Server (Python / FastAPI)]
   Session Audio Buffer (in-memory only, per call ID)
           │
           ▼
        VAD / Sliding-Window Chunker (Silero VAD + 3–5 s window, 0.5–1 s overlap)
           │
           ▼
        faster-whisper (CTranslate2, float16/int8_float16 on GPU or int8 on CPU)
           │
           ▼
        Transcript Aggregator (overlap deduplication + rolling context window)
           │
           ▼
        Custom Scam Detection Model (co-located on server, zero extra network hop)
           │  • Emits risk_score, label, matched indicators, transcript delta
           ▼
        JSON Events pushed back over same WSS connection
           │
           ▼
[Android Client]
UI / Alert Layer (RecorderService high-priority notification, heads-up warning, optional DB log)
```

### Why this architecture fits best
- **Still live & non-blocking**: `RecordingThreadWav` does not write the final `.wav` file until `Recorder.stopRecording()` launches `CopyPcmToWav`, so post-save processing cannot be live. Teeing raw PCM right after `AudioRecord.read(...)` avoids double transcoding and keeps recording unaffected by network jitter or server latency.
- **Much lighter Android app**: Moving `faster-whisper` and the scam model server-side eliminates NDK/CMake builds, native `whisper.cpp` `.so` libraries, 16 KB page-alignment concerns for Whisper, on-device model downloads, heavy mobile RAM usage, and CPU/thermal drain during long calls.
- **Better accuracy & faster iteration**: Server GPUs can run larger/more accurate `faster-whisper` models (e.g., `base.en`, `small`, `distil-large-v3`, `large-v3-turbo`) with lower latency than mobile CPUs, and you can update both ASR and the custom scam classifier without shipping a new APK.
- **Optional local audio retention**: Decoupling the tee lets you disable saving raw call audio to disk on the device while still streaming live for scam detection.

### Trade-offs & risks to account for early
- **Privacy & regulatory sensitivity**: Call audio leaves the device. You need **explicit user consent/disclosure**, TLS 1.2+ encryption in transit, ephemeral in-memory processing on the server (no disk persistence unless explicitly opted in), and a clear privacy policy covering two-party consent jurisdictions.
- **Connectivity & cellular latency**: Requires stable internet during calls. Use Opus compression if streaming on mobile data (~24–32 kbps vs ~256 kbps for raw 16 kHz int16 PCM), bounded drop-oldest queues, and graceful offline/degraded UX.
- **Operating cost & concurrency**: Each active call consumes server bandwidth and GPU/CPU time. Gate inference with VAD so silence doesn't burn compute, and load-test target concurrent calls.
- **Android call-audio capture limitation**: `CAPTURE_AUDIO_OUTPUT` is a signature/privileged permission unavailable to third-party apps. On Android 10+, capturing the remote party's voice via `VOICE_CALL` fails on most unrooted devices (`RecordingThread` already defaults to `VOICE_RECOGNITION`). Validate acoustic capture (e.g., speakerphone / mic path) on target devices before committing to UX assumptions.

---

## 2. Planned Code Changes by Component

### 2.1 Audio Capture & Live PCM Tee (`app/src/main/java/net/synapticweb/callrecorder/recorder/`)
- **`RecordingThread.java`**
  - Add a callback/listener interface (e.g., `PcmChunkListener`) or inject a `PcmRingBuffer` shared with the streaming client.
  - Capture the actual `length` returned by `audioRecord.read(...)` and emit only valid samples (`0..length`).
  - Consider switching capture sample rate to `16000` Hz when high-fidelity call archiving is not required (eliminates resampling overhead on the phone). Otherwise keep `44100` Hz for saving and resample inside the streamer worker.
  - Fix deprecated `android.preference.PreferenceManager` import → `androidx.preference.PreferenceManager`.
- **`RecordingThreadAac.java`**
  - Inside `handleCodecInput(...)`, push a copy of `audioRecordData[0..length]` into the non-blocking ring buffer right after `audioRecord.read(...)` and before `mediaCodec.queueInputBuffer(...)`.
  - Pass `length` (not full `audioRecordData.length`) to `codecBuffer.put(audioRecordData, 0, length)`.
  - Migrate deprecated `getInputBuffers()` / `getOutputBuffers()` to `getInputBuffer(index)` / `getOutputBuffer(index)` (safe since `minSdkVersion` is 21).
- **`RecordingThreadWav.java`**
  - Push `data[0..length]` into the non-blocking ring buffer right after `audioRecord.read(...)`.
  - Fix existing bug: write `outputStream.write(data, 0, length)` instead of `outputStream.write(data)`.
  - Fix existing bug in `CopyPcmToWav.run()`: capture `int read; while ((read = tmpInput.read(buffer)) != -1) { wavOutput.write(buffer, 0, read); }` instead of writing the entire 1 MB buffer.
- **`Recorder.java`**
  - Own the lifecycle of the `PcmRingBuffer` and `ScamStreamClient` (open WebSocket session in `startRecording(...)`, send `end` frame, drain/close cleanly in `stopRecording()`).
  - Add a preference toggle for **save audio vs. live-analyze only** (and an explicit opt-in toggle for server-side analysis).
  - Wait for or coordinate completion of `CopyPcmToWav` before marking a WAV recording ready.
- **`RecorderService.java`**
  - Wire incoming server risk-score/alert events to a **dedicated high-priority alert notification channel** (separate from the `IMPORTANCE_LOW` recording status channel `call_recorder_channel`).
  - Add a subtle status update when live server connection is lost/reconnecting.
  - Add `PendingIntent.FLAG_IMMUTABLE` (or `FLAG_MUTABLE` where required) to all `PendingIntent.getActivity(...)` and `PendingIntent.getBroadcast(...)` calls (currently `0`, which throws on Android 12+).
  - Cleanly close the WebSocket stream and worker threads in `onDestroy()` (including when `recorder.hasError()` is true).
  - Use `Build.VERSION` guards and ensure `startForeground(...)` specifies the service type on Android 14+.
- **`CallReceiver.java`**
  - Document and handle `EXTRA_INCOMING_NUMBER == null` on Android 9+ (`Build.VERSION_CODES.P`) when `READ_CALL_LOG` is absent.
  - Replace the brittle static `serviceStarted` boolean with a resilient service state check (e.g., querying `RecorderService.getService() != null` or explicit state machine) to avoid stuck state on call waiting/holds or process death.

### 2.2 New Android Streaming Client (`net.synapticweb.callrecorder.stream/`)
*(No NDK / CMake / `whisper.cpp` JNI required on Android.)*
- **`PcmRingBuffer`**: Bounded, thread-safe, non-blocking ring buffer (drop-oldest on overrun so `AudioRecord` never stalls).
- **`Resampler`**: Stereo → mono downmix and 44.1 kHz → 16 kHz int16 PCM resampling (skipped if capturing directly at 16 kHz mono).
- **Optional `AudioEncoder`**: Opus encoding (via `MediaCodec` `audio/opus` on API 29+ or lightweight wrapper) to shrink cellular upload bandwidth from ~256 kbps to ~24–32 kbps.
- **`ScamStreamClient`** (e.g., using `OkHttp` WebSocket):
  - Connects over `wss://` with short-lived auth token (do **not** hardcode API secrets in the APK).
  - Sends session header JSON: `{ "type": "start", "call_id": "...", "sample_rate": 16000, "encoding": "pcm_s16le" | "opus", "channels": 1, "direction": "incoming" | "outgoing" }`.
  - Streams fixed-size binary audio frames (e.g., 100–250 ms per frame).
  - Sends `{ "type": "end" }` on call hang-up.
  - Parses incoming server events: `{ "type": "score" | "alert" | "transcript", "risk_score": 0.0..1.0, "label": "...", "indicators": [...], "text": "...", "ts_ms": ... }`.
  - Handles timeouts, exponential backoff reconnect, and graceful degradation when offline.
- **`AlertPolicy`**: Client-side throttling / hysteresis safety check so repeated high-risk frames don't spam the user with sound/vibration alerts.

### 2.3 New Server-Side Service (`faster-whisper` + Custom Scam Model)
Create a separate backend service (e.g., `server/` directory or dedicated repo) using Python:
- **Transport / API**: FastAPI (or Starlette / aiohttp) exposing `WSS /v1/stream`.
  - Authenticate every WebSocket handshake (JWT/session token), enforce TLS at the reverse proxy (nginx/Caddy/Cloud LB), rate-limit connections, and enforce max call duration + max frame size.
- **Session State & Audio Buffer**:
  - Maintain an **in-memory** rolling audio buffer per active `call_id` (wipe immediately on disconnect/timeout; do not write raw call audio to disk by default).
  - If client sends Opus, decode to 16 kHz mono `float32` PCM (`[-1.0, 1.0]`). If client sends `pcm_s16le`, normalize directly (`int16 / 32768.0`).
- **ASR Worker (`faster-whisper`)**:
  - Load a single shared `WhisperModel` instance per worker process (CTranslate2 backend):
    - GPU: `compute_type="float16"` or `"int8_float16"` (e.g., `base.en`, `small`, `distil-large-v3`, or `large-v3-turbo`).
    - CPU fallback: `compute_type="int8"` with tuned `cpu_threads` and `num_workers`.
  - Enable `vad_filter=True` (Silero VAD built into `faster-whisper`) to skip silence and avoid hallucinations.
  - Run chunked inference on a sliding window (e.g., 3–5 s window with 0.5–1 s overlap) or VAD-segmented utterances.
  - Use a bounded task queue with backpressure/dropping of stale windows if GPU/CPU falls behind so latency never spirals upward.
- **Transcript Aggregator**:
  - Deduplicate overlapping text between consecutive `faster-whisper` windows and keep a bounded rolling transcript window per `call_id`.
- **Custom Scam Detection Classifier**:
  - Co-locate in the same service/host to avoid extra network hops.
  - Run on every meaningful transcript delta (and optionally final flush at call end).
  - Apply smoothing/hysteresis (e.g., require score ≥ threshold across `N` windows or a high-confidence trigger) before emitting `"type": "alert"`.
- **Model & Config Management**:
  - Version both the `faster-whisper` model name/revision and the custom scam classifier version, returning `model_version` in responses for telemetry/debugging.
  - Expose `/healthz` and `/metrics` (active calls, RTF, queue depth, inference latency p50/p95, error rate).

### 2.4 Database & Data Model (Optional Persistence)
- If storing transcripts or scam risk scores locally:
  - Update `RecordingsContract.java`, `Recording.java`, and `RepositoryImpl.java`.
  - Increment `CallRecorderDbHelper.DATABASE_VERSION` from `3` to `4` and implement a proper `onUpgrade(db, 3, 4)` migration (e.g., adding `scam_score`, `scam_label`, `transcript_summary`, `model_version`).

### 2.5 Configuration & Security (`AndroidManifest.xml`, `gradle`)
- Set `android:usesCleartextTraffic="false"` (currently `true` in `app/src/main/AndroidManifest.xml`) and add a `network_security_config.xml` if communicating with a backend API.
- Add `android:foregroundServiceType="microphone"` (and `"phoneCall"` only if meeting Play policy) to `<service android:name=".recorder.RecorderService" />`.
- Add `<uses-permission android:name="android.permission.POST_NOTIFICATIONS" />` and runtime request flow for Android 13+.
- Consider removing `CAPTURE_AUDIO_OUTPUT` from the manifest (privileged permission; triggers lint warnings / policy scrutiny on non-system builds).

---

## 3. Mandatory Maintenance Updates (2020 Codebase → Modern Android)

| Area | Current State (2020) | Required Update |
| --- | --- | --- |
| **Gradle Wrapper** | `gradle-6.1.1-all.zip` | Upgrade to Gradle 8.x compatible with target AGP |
| **Android Gradle Plugin** | `com.android.tools.build:gradle:4.0.0` | Upgrade to AGP 8.x; add `namespace` in `app/build.gradle` |
| **Compile / Target SDK** | `compileSdkVersion 29`, `targetSdkVersion 29` | Upgrade to current stable SDK (API 35+); `buildToolsVersion` managed by AGP |
| **Repositories** | `jcenter()` and `https://maven.fabric.io/public` | Remove `jcenter()` (shut down) and Fabric repo; use `mavenCentral()` + `google()` |
| **Crash Reporting** | `io.fabric.tools:gradle:1.31.2`, `crashlytics:2.10.1` | Migrate to `com.google.firebase:firebase-crashlytics` and updated `google-services` plugin |
| **Dependencies** | `appcompat:1.1.0`, `material:1.1.0`, `dagger:2.27`, `acra:5.5.0`, `android-image-cropper:2.8.0`, `storage-chooser:2.0.4.4` | Upgrade AndroidX/Dagger/Firebase; add `okhttp` for WSS streaming; replace abandoned JitPack/JCenter libs as needed |
| **Storage** | Legacy `READ/WRITE_EXTERNAL_STORAGE` + arbitrary folder paths | Migrate to Scoped Storage / app-specific storage / SAF (`ACTION_OPEN_DOCUMENT_TREE`) |
| **Notifications & Intents** | `PendingIntent` flags `0`; no `POST_NOTIFICATIONS` | Add `FLAG_IMMUTABLE`/`FLAG_MUTABLE`; request notification permission at runtime |
| **Foreground Services** | Untyped `RecorderService` | Declare `foregroundServiceType="microphone"` and handle Android 12+ foreground start restrictions |
| **Java / Kotlin** | Java 8, `android.preference.*` | JDK 17 toolchain for AGP 8+; migrate to `androidx.preference.*` |
| **Release Shrinking** | `minifyEnabled false` | Enable R8 (`minifyEnabled true`) with keep rules for Dagger, ACRA, OkHttp/JSON models |
| **Transport Security** | `android:usesCleartextTraffic="true"` | Set `false`; enforce `wss://` + TLS 1.2+ and `network_security_config.xml` |
| **Server Maintenance** | None yet | Pin `faster-whisper`, `ctranslate2`, CUDA/cuDNN versions; containerize (Docker), monitor GPU VRAM/RTF, rotate auth keys/TLS certs |
| **App/Package Naming** | `net.synapticweb.callrecorder.gpcompliant` | Rename `applicationId`, package, and branding to comply with license |

---

## 4. Legal, License & Privacy Maintenance

- **SW Call Recorder License (`LICENSE.md`)**:
  - Section 3.2 imposes strict conditions on derivative software products:
    1. Source form of the derivative product must be available **free of charge**.
    2. **Every source file** must include an attribution notice stating it is based on modifications of SW Call Recorder.
    3. The Licensor (`synapticwebb@gmail.com`) must be **notified in writing**.
    4. The derivative product must **not** use the same or a closely resembling name.
  - Before any commercial/closed-source distribution, either obtain explicit written permission from the Licensor or re-implement the recording layer cleanly from scratch.
- **User Consent & Regulatory Compliance**:
  - Display clear disclosure/consent UI before recording or streaming call audio to the server (two-party consent laws vary by jurisdiction).
  - Encrypt all streamed audio and returned events in transit (`wss://`, TLS 1.2+), process audio in memory only by default (zero disk retention unless explicitly opted in), redact/minimize PII in logs, and document data handling in the app privacy policy.

---

## 5. Verification & Testing Checklist

Before merging changes to the audio/streaming/server pipeline, verify:
1. **Android unit tests**:
   - `PcmRingBuffer`: concurrent producer/consumer, overrun drops oldest cleanly without blocking or crashing.
   - `Resampler`: 44.1 kHz stereo int16 → 16 kHz mono int16 preserves duration and sample bounds.
   - `ScamStreamClient` & `AlertPolicy`: framing, malformed JSON handling, reconnect backoff, threshold/hysteresis logic.
2. **Server tests**:
   - WebSocket protocol tests: `start` → binary audio frames → `score`/`alert` → `end`, auth rejection, max duration/frame size enforcement, cleanup on abrupt disconnect.
   - `faster-whisper` smoke & accuracy tests: verify VAD filters silence, measure RTF (target < 0.5 per stream), and verify overlap deduplication.
   - Custom scam model tests: latency, confidence threshold calibration, and false-positive rate on benign calls.
3. **Existing test suite**: Update Robolectric/AndroidX test versions in `app/build.gradle` and keep `app/src/test` and `app/src/androidTest` passing.
4. **End-to-end / device verification**:
   - Confirm `AudioRecord` does not drop frames while streaming over unstable 4G/5G/Wi-Fi.
   - Measure end-to-end latency (spoken phrase → `faster-whisper` transcript → scam score → Android notification) and mobile bandwidth usage (PCM vs Opus).
   - Verify both modes: **Save Audio + Live Detect** and **Live Detect Only (no audio persisted locally or on server)**.
   - Verify graceful behavior when the call ends mid-inference or the network drops (clean disconnect, no leaked threads, sockets, or server buffers).

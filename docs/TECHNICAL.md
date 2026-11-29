# Technical Reference

## 1. Root Cause: MacBook Pro Right-Speaker-Only Playout

In WebRTC's macOS audio device module (`modules/audio_device/mac/audio_device_mac.cc`), compiled directly into Discord's `discord_voice.node`:

1. **`AudioDeviceMac::Init()`** queries `sysctlbyname("hw.model", ...)` and checks `strncmp(buf, "MacBookPro", 10) == 0`. If matched, it sets `_macBookPro = true`.
2. **`AudioDeviceMac::InitPlayout()`** and **`AudioDeviceMac::HandleDataSourceChange()`** query `kAudioDevicePropertyDataSource` on the output device. When `_macBookPro` is true and `dataSource == 'ispk'` (`0x6973706b`, internal speakers), they set `_macBookProPanRight = true`.
3. **`AudioDeviceMac::RenderWorkerThread()`** checks:
   ```cpp
   if (_macBookProPanRight && (_playChannels == 2)) {
     // Mix entirely into the right channel and zero the left channel.
     ...
     pPlayBuffer[sampleIdx] = 0;
     pPlayBuffer[sampleIdx + 1] = static_cast<SInt16>(sampleInt32);
   }
   ```

### Playback Patch Sites (4 per architecture, 8 total in Universal binary)

| Site ID | Symbol | arm64 Patch | x86_64 Patch |
| :--- | :--- | :--- | :--- |
| `playback.init_macbookpro` | `__ZN6webrtc14AudioDeviceMac4InitEv` | `mov wR, #1` → `mov wR, #0` after `"MacBookP"`/`"ro"` check | `movb $1, disp32(%r)` → `movb $0` after `MacBookP` check |
| `playback.init_playout_ispk` | `__ZN6webrtc14AudioDeviceMac11InitPlayoutEv` | `mov wR, #1` → `mov wR, #0` after `'ispk'` check | `movb $1, disp32(%r)` → `movb $0` after `0x6973706b` check |
| `playback.datasource_change_ispk` | `__ZN6webrtc14AudioDeviceMac22HandleDataSourceChangeEj26AudioObjectPropertyAddress` | `mov wR, #1` → `mov wR, #0` after `'ispk'` check | `movb $1, disp32(%r)` → `movb $0` after `0x6973706b` check |
| `playback.render_bypass` | `__ZN6webrtc14AudioDeviceMac18RenderWorkerThreadEv` | `b.ne <skip>` → `b <skip>` on `_macBookProPanRight == 1` guard | `jne <skip>` (`0f 85`) → `nop; jmp <skip>` (`90 e9`) |

---

## 2. Optional Stereo Transmit Patch Sites (8 per architecture, 16 total)

| Site ID | Symbol | Required | Effect |
| :--- | :--- | :---: | :--- |
| `transmit.downmix_ret` | `_downmix_and_resample` | Yes | Immediate `ret` — skips stereo→mono downmix |
| `transmit.frame_rate_48k` | `EngineAudioTransport::CreateAudioFrameToProcess` | No | Promotes `32000` Hz ladder rung to `48000` Hz |
| `transmit.frame_channels_2` | `EngineAudioTransport::CreateAudioFrameToProcess` | Yes | Forces/preserves 2-channel `AudioFrame` (`+0x28`) |
| `transmit.sdp_create_stream` | `LocalUser::CreateAudioStream` | Yes | Always advertises `stereo="1"` in SDP |
| `transmit.sdp_commit_codec` | `LocalUser::CommitAudioCodec` | Yes | Always advertises `stereo="1"` in SDP |
| `transmit.hpf_ret` | `webrtc::HighPassFilter::Process` | No | Immediate `ret` — bypasses high-pass filter |
| `transmit.apm_bypass` | `CapturedAudioProcessor::Process` | No | Unconditionally branches past the WebRTC APM vtable `+0xc0` call |
| `transmit.opus_isok` | `AudioEncoderOpusConfig::IsOk` | No | Always returns `true` (`1`) |

---

## 3. Code Signing & macOS TCC Notes

- `discord_voice.node` is loaded via `dlopen` inside `<AppName> Helper (Renderer).app`.
- Modifying `discord_voice.node` invalidates its original code signature; macOS requires it to be ad-hoc signed (`codesign --force --sign -`) and requires the Renderer Helper to hold `com.apple.security.cs.disable-library-validation`.
- Only `<AppName> Helper (Renderer).app` is re-signed (preserving all original entitlements). No other frameworks or Electron binaries inside the `.app` bundle are touched.
- Because re-signing the helper breaks the outer bundle's resource seal, macOS TCC falls back from bundle-ID keying to executable-path keying for Screen Recording permission. Adding `/Applications/Discord.app/Contents/MacOS/Discord` once restores screen sharing.
- Restoring via `revert` puts both the pristine `discord_voice.node` and the original `<AppName> Helper (Renderer).app` backup back in place.

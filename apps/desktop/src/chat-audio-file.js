const crypto = require('node:crypto');
const path = require('node:path');

// Audio files a web chat made (for example Muse's text-to-speech clips) and
// TEAMYRA saves into a job's workspace: allowed extensions, a check of the
// first bytes, and the SHA256 the chat reports for the file.
const MAX_AUDIO_BYTES = 50 * 1024 * 1024;

// Extension -> the container sniffAudio() must find in the bytes.
const AUDIO_FORMATS = {
  mp3: { extensions: ['.mp3'], accepts: ['mp3'] },
  wav: { extensions: ['.wav'], accepts: ['wav'] },
  m4a: { extensions: ['.m4a', '.mp4a'], accepts: ['m4a'] },
  aac: { extensions: ['.aac'], accepts: ['aac', 'm4a'] },
  ogg: { extensions: ['.ogg', '.oga', '.opus'], accepts: ['ogg'] },
  flac: { extensions: ['.flac'], accepts: ['flac'] }
};

function audioFormatForPath(file) {
  const extension = path.extname(String(file || '')).toLowerCase();
  return Object.keys(AUDIO_FORMATS).find(format => AUDIO_FORMATS[format].extensions.includes(extension)) || null;
}

// The container of an audio file, from its first bytes; null when it is not
// one of the formats above (an HTML error page, an empty or cut file).
function sniffAudio(bytes) {
  if (!Buffer.isBuffer(bytes) || bytes.length < 12) return null;
  const ascii = (start, end) => bytes.toString('latin1', start, end);
  if (ascii(0, 3) === 'ID3') return 'mp3';
  if (ascii(0, 4) === 'RIFF' && ascii(8, 12) === 'WAVE') return 'wav';
  if (ascii(0, 4) === 'OggS') return 'ogg';
  if (ascii(0, 4) === 'fLaC') return 'flac';
  if (ascii(4, 8) === 'ftyp') return 'm4a';
  if (bytes[0] === 0xff) {
    // ADTS AAC: 12 sync bits and layer 00. MPEG audio: 11 sync bits and a
    // layer other than 00 (MP3 is layer III).
    if ((bytes[1] & 0xf6) === 0xf0) return 'aac';
    if ((bytes[1] & 0xe0) === 0xe0 && (bytes[1] & 0x06) !== 0) return 'mp3';
  }
  return null;
}

function sha256(bytes) {
  return crypto.createHash('sha256').update(bytes).digest('hex');
}

// A reported hash as 64 lowercase hex digits, or null when it is not one.
function normalSha256(value) {
  const text = typeof value === 'string' ? value.trim().toLowerCase().replace(/^sha256[:=]\s*/, '') : '';
  return /^[0-9a-f]{64}$/.test(text) ? text : null;
}

module.exports = { MAX_AUDIO_BYTES, AUDIO_FORMATS, audioFormatForPath, sniffAudio, sha256, normalSha256 };

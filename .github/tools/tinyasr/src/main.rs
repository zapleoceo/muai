// SPDX-License-Identifier: GPL-3.0-or-later
// C ABI 10, see upstream/include/tinyasr.h. Model and file stay on this thread.
use std::ffi::{c_char, c_void, CStr};
use std::io::{self, Read};
use std::{env, fs};

type Handle = *mut c_void;
unsafe extern "C" {
    fn tinyasr_version() -> u32;
    fn tinyasr_load(asr: *const u8, n: usize, vad: *const u8, m: usize,
                    err: *mut c_char, size: usize) -> Handle;
    fn tinyasr_free(model: Handle);
    fn tinyasr_file_new(model: Handle, lang: *const c_char, beam: u32,
                        err: *mut c_char, size: usize) -> Handle;
    fn tinyasr_file_push(file: Handle, pcm: *const f32, n: usize);
    fn tinyasr_file_finish(file: Handle);
    fn tinyasr_file_next(file: Handle) -> *const c_char;
    fn tinyasr_file_free(file: Handle);
}

fn pcm(wav: &[u8]) -> Result<&[u8], &'static str> {
    const BAD: &str = "Expected RIFF/WAVE PCM16 mono 16000 Hz";
    if wav.len() < 12 || &wav[..4] != b"RIFF" || &wav[8..12] != b"WAVE"
        || u32::from_le_bytes(wav[4..8].try_into().unwrap()) as usize != wav.len() - 8 {
        return Err(BAD);
    }
    let mut chunks = &wav[12..];
    let mut format = false;
    let mut data = None;
    while !chunks.is_empty() {
        let head = chunks.get(..8).ok_or(BAD)?;
        let n = u32::from_le_bytes(head[4..].try_into().unwrap()) as usize;
        let bytes = chunks.get(8..8 + n).ok_or(BAD)?;
        match &head[..4] {
            b"fmt " => {
                if format || bytes != [1,0,1,0,128,62,0,0,0,125,0,0,2,0,16,0] {
                    return Err(BAD);
                }
                format = true;
            }
            b"data" => {
                if !format || data.is_some() || n == 0 || n % 2 != 0 {
                    return Err(BAD);
                }
                data = Some(bytes);
            }
            _ => {}
        }
        chunks = chunks.get(8 + n + n % 2..).ok_or(BAD)?;
    }
    data.ok_or(BAD)
}

fn drain(file: Handle) {
    loop {
        // The returned JSON is owned by file until the next call.
        let next = unsafe { tinyasr_file_next(file) };
        if next.is_null() {
            break;
        }
        println!("{}", unsafe { CStr::from_ptr(next) }.to_string_lossy());
    }
}

fn main() -> Result<(), Box<dyn std::error::Error>> {
    let mut args = env::args_os().skip(1);
    let path = args.next().ok_or("Usage: tinyasr-wav.exe INPUT.wav")?;
    if args.next().is_some() {
        return Err("Expected one WAV path".into());
    }
    const MAX: u64 = 64 * 1024 * 1024;
    let mut wav = Vec::new();
    fs::File::open(path)?.take(MAX + 1).read_to_end(&mut wav)?;
    if wav.len() as u64 > MAX {
        return Err("WAV exceeds 64 MiB".into());
    }
    let audio = pcm(&wav)?;
    let dir = env::current_exe()?.parent().unwrap().to_owned();
    let asr = fs::read(dir.join("en-ru-uk.tzf"))?;
    let vad = fs::read(dir.join("silero_vad.onnx"))?;
    let mut error = [0 as c_char; 512];
    // Both model buffers are live during load. The file is freed before its model.
    unsafe {
        if tinyasr::version() != 10 || tinyasr_version() != 10 {
            return Err("Unexpected TinyASR ABI".into());
        }
        let model = tinyasr_load(asr.as_ptr(), asr.len(), vad.as_ptr(), vad.len(),
                                 error.as_mut_ptr(), error.len());
        if model.is_null() {
            return Err("Could not load TinyASR models".into());
        }
        let file = tinyasr_file_new(model, c"ru".as_ptr(), 0, error.as_mut_ptr(), error.len());
        if file.is_null() {
            tinyasr_free(model);
            return Err("Russian recognition unavailable".into());
        }
        for chunk in audio.chunks(32000) {
            let samples: Vec<f32> = chunk.chunks_exact(2)
                .map(|s| f32::from(i16::from_le_bytes([s[0], s[1]])) / 32768.0)
                .collect();
            tinyasr_file_push(file, samples.as_ptr(), samples.len());
            drain(file);
        }
        tinyasr_file_finish(file);
        drain(file);
        tinyasr_file_free(file);
    }
    eprintln!("abi=10 lang=ru samples={}", audio.len() / 2);
    io::Write::flush(&mut io::stdout())?;
    Ok(())
}

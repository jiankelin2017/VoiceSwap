# -*- coding: utf-8 -*-
"""VoiceSwap —— 识别当前时间线的素材，把结果写进 Resolve 的转录库（替换它的模型）。

用旧插件那份 runtime 的 python 跑（模型也是那份）：
    python voiceswap.py                 # 识别当前时间线 → 出 SRT → 写转录
    python voiceswap.py --no-inject     # 只出 SRT，不动 Resolve
    python voiceswap.py --file a.mp4    # 脱离 Resolve，直接识别一个文件
    python voiceswap.py --strip-punct   # 转录也不带标点（默认带标点，好读）

它做的三步：
    ① 对素材文件跑 Qwen3-ASR（强制对齐 → 词级时间 → 短句）
    ② 写 SRT（按字幕习惯去标点）
    ③ 转成 Resolve 的 Transcription（**保留标点**，面板里好读）写回去

粗剪不在这里做 —— 交给 Resolve 的「文本」面板（原生 ripple / 撤销）。
"""
import argparse
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
# 程序目录：标准安装是 <根>\core，开发布局是 c 这个 junction（多半指向 01_核心）
_ROOT = os.path.dirname(HERE)
CORE = next((os.path.realpath(os.path.join(_ROOT, n)) for n in ("core", "c")
             if os.path.isdir(os.path.join(_ROOT, n))),
            os.path.join(_ROOT, "core"))
sys.path.insert(0, CORE)

import asr_engine  # noqa: E402
import resolve_io  # noqa: E402
import transcription as TR  # noqa: E402

_STRIP = set(
    asr_engine.END_PUNCT + asr_engine.PAUSE_PUNCT + asr_engine.CLOSERS
    + "“”‘’《》〈〉【】[]{}（）()~·,.;:!?\"'`"
)


_ASR_LANG_MAP = {
    "zh": "Chinese", "zh-cn": "Chinese", "zh-hans": "Chinese", "zh-sg": "Chinese",
    "chinese": "Chinese", "中文": "Chinese", "普通话": "Chinese", "国语": "Chinese",
    "zh-hk": "Cantonese", "zh-hant": "Chinese", "zh-tw": "Chinese",
    "yue": "Cantonese", "cantonese": "Cantonese", "粤语": "Cantonese",
    "en": "English", "en-us": "English", "en-gb": "English", "english": "English",
    "英文": "English", "英语": "English",
    "ja": "Japanese", "ja-jp": "Japanese", "japanese": "Japanese", "日语": "Japanese",
    "ko": "Korean", "ko-kr": "Korean", "korean": "Korean", "韩语": "Korean",
    "fr": "French", "french": "French", "de": "German", "german": "German",
    "es": "Spanish", "spanish": "Spanish", "ru": "Russian", "russian": "Russian",
    "pt": "Portuguese", "portuguese": "Portuguese", "it": "Italian",
    "italian": "Italian", "ar": "Arabic", "arabic": "Arabic",
    "tr": "Turkish", "turkish": "Turkish", "vi": "Vietnamese",
    "vietnamese": "Vietnamese", "th": "Thai", "thai": "Thai",
    "id": "Indonesian", "indonesian": "Indonesian", "nl": "Dutch",
    "dutch": "Dutch", "pl": "Polish", "polish": "Polish",
}


def project_asr_lang(proj):
    """按工程「转录语言」设置决定 ASR 语言，别硬编码 Chinese。

    Resolve 的 transcriptionLanguage 可能是 'auto' / 'en' / 'zh-CN'；
    认不出的值或读取失败退回 Chinese（保持旧行为）。
    """
    raw = ""
    try:
        raw = str(proj.GetSetting("transcriptionLanguage") or "").strip()
    except Exception:
        raw = ""
    if not raw and proj is not None and hasattr(proj, "GetSettings"):
        try:
            d = proj.GetSettings() or {}
            if isinstance(d, dict):
                raw = str(d.get("transcriptionLanguage") or "").strip()
        except Exception:
            raw = ""
    if not raw:
        return "Chinese"
    low = raw.lower()
    if low in ("auto", "自动", "自动识别", "自动检测"):
        return "Auto"
    return _ASR_LANG_MAP.get(low, "Chinese")


def log(msg):
    print("%s %s" % (time.strftime("%H:%M:%S"), msg), flush=True)


def strip_punct(t):
    return "".join(ch for ch in (t or "") if ch not in _STRIP).strip()


def run_asr(path, model=None, out_dir=None, chars=12, lang="Chinese"):
    t0 = time.time()
    log("识别：%s（语言 %s）" % (path, lang))
    eng = asr_engine.Engine(log=log, asr_model=model or None)
    eng.load()
    log("模型就绪（%.1f 秒）" % (time.time() - t0))
    # ★ 保留标点：转录要用它；SRT 下面单独去掉
    blocks, stats = eng.run(path, lang=lang, max_chars=chars,
                            strip_all_punct=False, trim_punct=False,
                            min_dur=0.04, split_pause=False)
    dur = time.time() - t0
    # ★ SRT 默认跟原视频放同一目录（你要的就是这个习惯）；不可写时退回项目 output\
    out_dir = out_dir or os.path.dirname(os.path.abspath(path))
    try:
        os.makedirs(out_dir, exist_ok=True)
        probe = os.path.join(out_dir, ".voiceswap_write_test")
        with open(probe, "w", encoding="utf-8") as f:
            f.write("1")
        os.remove(probe)
    except OSError as e:
        fallback = os.path.join(os.path.dirname(CORE), "output")
        log("原视频目录不可写（%s），SRT 改放：%s" % (e, fallback))
        out_dir = fallback
        os.makedirs(out_dir, exist_ok=True)
    srt = os.path.join(out_dir, os.path.splitext(os.path.basename(path))[0] + ".srt")
    asr_engine.write_srt([(s, e, strip_punct(t)) for s, e, t in blocks], srt)
    log("识别完成：%d 条字幕，用时 %.1f 秒（音频 %.0f 秒，%.1f× 实时）"
        % (len(blocks), dur, stats.get("duration", 0) or 0,
           ((stats.get("duration") or 0) / dur) if dur else 0))
    log("SRT（去标点，交付用）：%s" % srt)
    return srt, blocks, stats


def inject_blocks(tl, mp, blocks, fps, backup_key, media=None, strip=False,
                  lang="Chinese", drop_frame=False):
    """把识别块（源时间）直接写成转录，避开 SRT 的"去标点"损失。"""
    cues = [(TR._TC.seconds_to_frame(s, fps), TR._TC.seconds_to_frame(e, fps),
             (strip_punct(t) if strip else t)) for s, e, t in blocks]
    if media is None:
        try:
            clips = TR.all_timeline_clips(tl)
            if clips:
                media = clips[0]["item"].GetMediaPoolItem()
        except Exception:
            media = None
    df = bool(drop_frame)
    if media is not None:
        try:
            if TR._TC.is_df_tc(str(media.GetClipProperty("Start TC") or "")):
                df = True
        except Exception:
            pass
    # ★ 素材 Start TC 非零：识别块是文件 0 帧基准，写转录要按 Start TC 平移
    base_frame = (TR.media_start_frame(media, fps, df)
                  if media is not None else 0)
    doc = TR.build_doc(cues, fps, base_frame=base_frame, drop_frame=df,
                       language=TR.doc_language(lang))
    return TR.inject_doc(mp, tl, doc, fps, backup_key=backup_key, media=media,
                         log=log, drop_frame=df)


def main():
    ap = argparse.ArgumentParser(description="VoiceSwap：识别 → SRT → 写进 Resolve 转录")
    ap.add_argument("--file", help="跳过 Resolve，直接识别这个文件")
    ap.add_argument("--out", help="SRT 输出目录（默认 <项目>/output）")
    ap.add_argument("--model", help="自定义 ASR 模型目录")
    ap.add_argument("--no-inject", action="store_true", help="只出 SRT，不写转录")
    ap.add_argument("--chars", type=int, default=12,
                    help="每行最大字数（ASR 切行用，按字符不是字节）")
    ap.add_argument("--strip-punct", action="store_true",
                    help="转录也去掉标点（默认保留，面板里好读）")
    args = ap.parse_args()

    if args.file:
        if not os.path.exists(args.file):
            log("文件不存在：%s" % args.file)
            return 2
        run_asr(args.file, args.model, args.out, args.chars)
        return 0

    rs = resolve_io.connect(log=log)
    if not rs:
        return 2
    proj, tl, mp = resolve_io.ctx(rs)
    if not tl:
        log("当前没有打开的时间线")
        return 2
    fps = resolve_io.timeline_fps(tl)
    log("时间线：%s（fps %.2f）" % (tl.GetName(), fps))

    path, media_item, why = resolve_io.source_file(tl, log=log)
    if not path:
        log("无法识别素材：%s" % why)
        log("  · 时间线上的片段必须来自同一个素材（剪过没关系）")
        return 3

    asr_lang = project_asr_lang(proj)
    df = bool(TR.drop_frame_of(tl) or TR.drop_frame_of(proj))
    srt, blocks, _stats = run_asr(path, args.model, args.out, args.chars,
                                  lang=asr_lang)
    if args.no_inject:
        log("--no-inject：跳过写转录")
        return 0

    res = inject_blocks(tl, mp, blocks, fps, backup_key=srt,
                        media=media_item, strip=args.strip_punct,
                        lang=asr_lang, drop_frame=df)
    if res.get("ok"):
        log("转录已替换：%d 段 / %d 词（素材=%s）%s"
            % (res["segments"], res["words"], res["media"],
               "（降级：省略词时间）" if res.get("fallback") else ""))
        if res.get("backup"):
            log("  旧转录备份%s：%s"
                % ("（已存在，未覆盖）" if res.get("backup_kept") else "已保存",
                   res["backup"]))
        log("下一步：打开 Resolve 的「文本」面板 —— 里面应该是我们的中文了。")
        return 0
    log("转录未写入：%s" % (res.get("err") or res.get("note") or "未知原因"))
    return 4


if __name__ == "__main__":
    sys.exit(main())

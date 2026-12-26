"""Standalone presentation source adapter: metadata + sequential decoded PTS.

The existing product must retain admission, duration validation and source
custody. This adapter accepts metadata from an already-admitted recording.
It does not guess stream identity, fabricate missing PTS or change input
selection. The host verifies source identity through any recovery/remux.
"""
from dataclasses import dataclass
from contextlib import contextmanager
from pathlib import Path
import tempfile
import wave
import subprocess
from fractions import Fraction
from .observed_audio import ObservedAudioMap
from .presentation_pcm import SequentialPCM, command, packet_duration
from .source_frame_clock import source_snapshot


def _time(value):
    if value is None or value == "N/A" or isinstance(value,bool):
        raise ValueError("Presentation metadata unavailable")
    return Fraction(str(value))


@dataclass(frozen=True)
class PresentationSource:
    origin: Fraction
    video_index: int | None
    first_video: Fraction | None
    audio_ticks: tuple
    audio_starts: tuple

    @classmethod
    def from_metadata(cls, data, *, audio_only=False):
        origin=_time(data.get("format",{}).get("start_time"))
        streams=data.get("streams")
        if not isinstance(streams,list):
            raise ValueError("Presentation streams unavailable")
        video=[s for s in streams if s.get("codec_type")=="video"]
        # The ordinary OpenCV adapter has no demonstrated explicit video
        # stream binding. Do not label an ambiguous decoded stream v:0.
        if len(video)>1 and not audio_only:
            raise ValueError("Video stream binding unverified")
        if audio_only:
            video=[]  # No visual identity claimed on established audio-only path.
        ticks=[]
        starts=[]
        for s in streams:
            if s.get("codec_type")=="audio":
                try:
                    tick=_time(s.get("time_base"))
                except (ValueError,ArithmeticError):
                    tick=None
                ticks.append((int(s["index"]),tick if tick is not None and tick>0 else None))
                starts.append((int(s["index"]),s.get("start_pts") if type(s.get("start_pts")) is int else None))
        return cls(origin,int(video[0]["index"]) if video else None,
                   _time(video[0].get("start_time")) if video else None,tuple(ticks),tuple(starts))

    def audio_precision(self,index):
        for key,tick in self.audio_ticks:
            if key==index and tick is not None:return tick
        raise ValueError("Decoded audio stream is not bound to the recording")

    def audio_packet_start(self,index):
        return next((pts for key,pts in self.audio_starts if key==index),None)

    def relative_audio_frame(self,pts,rate,count):
        return Fraction(pts,rate)-self.origin,count,rate

    def audio_index(self, ordinal=0):
        if type(ordinal) is not int or not 0<=ordinal<len(self.audio_ticks):
            raise ValueError("Selected audio stream unavailable")
        return self.audio_ticks[ordinal][0]


@contextmanager
def clocked_audio(executable, path, source, *, ordinal=0, check_cancelled, scratch=None, expected_snapshot=None, ffprobe=None, metadata_timeout=None):
    """Prepare a private bounded-write clocked WAV for existing file ASR.

    No extra model invocation, no whole-file in-memory PCM, no extra
    deadline. The shared reader preserves actual decoded provenance before
    resampling. Caller owns original source binding and publication.
    """
    before=source_snapshot(path)
    if expected_snapshot is not None and before!=expected_snapshot:
        raise ValueError("Original media changed before audio decode")
    stream=source.audio_index(ordinal)
    tick=source.audio_precision(stream)
    observations=ObservedAudioMap(tick)
    end=None
    start_pts=source.audio_packet_start(stream)
    if ffprobe and metadata_timeout is not None and start_pts is not None:
        try:
            duration=packet_duration(ffprobe,path,f"a:{ordinal}",start_pts,tick,
                                     timeout=metadata_timeout,check_cancelled=check_cancelled)
            if duration is not None:
                candidate=Fraction(start_pts)*tick+duration-source.origin
                if candidate>0:
                    end=candidate
        except (OSError,ValueError,RuntimeError,subprocess.TimeoutExpired):
            # Only actual decoded EOF supplies the extent when packet metadata
            # is unavailable, never the duration of another track.
            end=None
    def observe(frame):
        pts,rate,count=frame
        observations.add(*source.relative_audio_frame(pts,rate,count))
    args=command(executable,path,f"0:{stream}",source.origin,end)
    with tempfile.TemporaryDirectory(prefix="vce-clock-audio-",dir=scratch) as directory:
        output=Path(directory)/"clock.wav"
        samples=0
        with wave.open(str(output),"wb") as writer, SequentialPCM(
                args,on_frame=observe,check_cancelled=check_cancelled,timeout=None) as pcm:
            writer.setnchannels(1);writer.setsampwidth(2);writer.setframerate(16000)
            while (part:=pcm.read_samples(32768)):
                writer.writeframesraw(part)
                samples+=len(part)//2
            pcm.finish()
        if source_snapshot(path)!=before:
            raise ValueError("Original media changed during audio decode")
        if not observations.observed or not samples:
            raise ValueError("No observed audio samples on source timeline")
        actual_end=Fraction(samples,16000)
        expected_end=min(observations.measured_end,end) if end is not None else observations.measured_end
        if abs(actual_end-expected_end)>observations.endpoint_precision+Fraction(1,16000):
            raise ValueError("Decoded PCM does not cover the original audio presentation")
        yield output,observations,samples,end


def _project_absent_words(raw, words, removed):
    """Remove only exact raw token spans; never fuzzy-delete a word."""
    text = raw if isinstance(raw,str) else ""
    cursor=0
    pieces=[]
    for i,word in enumerate(words):
        if not isinstance(word,dict):
            return None
        token=word.get("word") or word.get("text")
        if not isinstance(token,str) or not token.strip():
            return None
        token=token.strip()
        prefix=cursor
        while cursor<len(text) and text[cursor].isspace():
            cursor+=1
        if not text.startswith(token,cursor):
            return None
        cursor+=len(token)
        if i not in removed:
            pieces.append(text[prefix:cursor])
    if text[cursor:].strip():
        return None
    return "".join(pieces).strip()


def _word_text(words):
    """Only model tokens already present; no inferred missing text."""
    out=""
    for word in words:
        if not isinstance(word,dict):
            continue
        token=word.get("word") or word.get("text")
        if not isinstance(token,str) or not token:
            continue
        if (out and not out[-1].isspace() and not token[0].isspace()
                and token[0] not in ",.!?;:%)]}»”’"):
            out+=" "
        out+=token
    return out.strip()


def accept_audio_segments(segments, observed, samples, packet_end=None):
    """Keep genuine mixed text, exclude positively absent words from speech."""
    actual_end=Fraction(samples,16000)
    presentation_end=packet_end if packet_end is not None else actual_end
    precision=observed.endpoint_precision+Fraction(1,16000)
    def classify(row):
        try:
            start,end=row.get("start"),row.get("end")
            if not (type(start) in (int,float) and type(end) in (int,float)):
                raise ValueError("Unavailable timing")
            bounds=[str(start),str(end)]
            if Fraction(str(end))>actual_end:
                return "unknown",bounds
            return observed.classify(start,end),bounds
        except (TypeError,ValueError,ArithmeticError):
            return "unknown",None

    review={"absent_segments":[], "mixed_or_unknown_segments":[], "absent_words":[],
            "unverified_raw_segments":[]}
    accepted=[]
    # Actual observed coverage is retained once globally in diagnostics.
    observed_ranges=[(a,min(b,actual_end)) for a,b in observed.observed if a<actual_end]
    for ua,ub in observed.overlap_uncertain:
        # Conflicting decoded source positions are not reliable speech
        # coverage even though raw compensated PCM has samples.
        observed_ranges=[piece for a,b in observed_ranges for piece in
                         ((a,min(b,ua)),(max(a,ub),b)) if piece[0]<piece[1]]
    def overlap(bounds,ranges):
        return bounds is not None and any(a<Fraction(bounds[1]) and b>Fraction(bounds[0]) for a,b in ranges)
    def bad_midpoint(word):
        # Match the actual standalone scene attribution float midpoint
        # (word timestamps are not rounded here before that attribution).
        try:
            midpoint=Fraction(str((float(word["start"])+float(word["end"]))/2.0))
        except (KeyError,TypeError,ValueError,ArithmeticError):
            return False
        return midpoint>=actual_end or any(a<=midpoint<b for a,b in observed.missing)
    for row in segments:
        status,interval=classify(row)
        if status=="absent":
            review["absent_segments"].append(interval)
            continue
        incomplete_coverage=status!="covered"
        timing_uncertain=overlap(interval,observed.overlap_uncertain)
        if incomplete_coverage:
            review["mixed_or_unknown_segments"].append(interval)
        ranges=[]
        if interval:
            ranges.append(tuple(map(Fraction,interval)))
        if isinstance(row.get("words"),list):
            original_words=row["words"]
            words=[]
            removed=set()
            for index,word in enumerate(original_words):
                if isinstance(word,dict):
                    word_status,word_interval=classify(word)
                    if word_interval:
                        ranges.append(tuple(map(Fraction,word_interval)))
                    if word_status!="covered":
                        incomplete_coverage=True
                    if word_status=="absent":
                        review["absent_words"].append(word_interval)
                        removed.add(index)
                        continue
                    if overlap(word_interval,observed.overlap_uncertain) or bad_midpoint(word):
                        # Preserve mixed token as unassigned uncertainty,
                        # never place it into a nonexistent source interval.
                        word={**word,"start":None,"end":None}
                        timing_uncertain=True
                words.append(word)
            row={**row,"words":words}
            if removed:
                text=_project_absent_words(row.get("text"),original_words,removed)
                if text is None:
                    # Raw model text doesn't bind exactly to its word rows;
                    # retain it for diagnostic review but not scene evidence.
                    review["unverified_raw_segments"].append({"bounds":interval,
                                                               "text":row.get("text")})
                    text=_word_text(words)
                    timing_uncertain=True
                row["text"]=text
                if not text and not words:
                    continue
        if overlap(interval,observed.missing):
            current=row.get("words")
            if not isinstance(current,list) or not current or any(
                    not isinstance(word,dict) or classify(word)[1] is None for word in current):
                timing_uncertain=True
        if timing_uncertain:
            row={**row,"timing_uncertain":True}
            incomplete_coverage=True
        if incomplete_coverage:
            support=[]
            if ranges:
                lo=min(a for a,_ in ranges);hi=max(b for _,b in ranges)
                support=[(float(max(lo,a)),float(min(hi,b))) for a,b in observed_ranges
                         if max(lo,a)<min(hi,b)]
            row={**row,"_vce_source_partial":True,"_vce_source_support":support}
        accepted.append(row)
    ranges=lambda seq:[[str(a),str(min(b,actual_end))] for a,b in seq if a<actual_end]
    diag={"observed":ranges(observed.observed),"missing":ranges(observed.missing),
          "uncertain":ranges(observed.uncertain),"overlap_uncertain":ranges(observed.overlap_uncertain),
          "unobserved_tail":[[str(actual_end),str(presentation_end)]] if presentation_end-actual_end>precision else [],
          "decoded_samples":samples,"source_tick":str(observed.source_tick),"endpoint_precision":str(precision),
          "duration_source":"packet" if packet_end is not None else "decoded_eof",
          "presentation_start":str(observed.observed[0][0]),
          "presentation_end":str(presentation_end),"decoded_end":str(actual_end),
          **{k:v for k,v in review.items() if v}}
    return accepted,diag

"""Tiny standalone source/proxy evidence; never import the engine or models."""
import ast,json,re,subprocess,shutil,sys,tempfile,unittest,os,wave
from pathlib import Path
from typing import Dict,List,Any
import cv2,numpy as np
from PIL import Image
ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from vce_core.source_frame_clock import SourceFrameScan,SourceFrameTailMismatch,source_snapshot
from vce_core.video_timeline_error import VideoTimelineError
from vce_core.standalone_timeline import PresentationSource,accept_audio_segments,clocked_audio
from vce_core.observed_audio import ObservedAudioMap
from fractions import Fraction
import struct
FFMPEG=shutil.which('ffmpeg');FFPROBE=shutil.which('ffprobe')
NAMES={'compute_hsv_histogram','_vce_video_packet_end','_vce_video_packet_span','_vce_video_timeline','TimestampVideoReader','detect_scenes','resize_keep_aspect','sample_keyframes_for_scene','_vce_detect_scenes_fast','_vce_asr_interval','_vce_asr_alignment','_vce_asr_whole_in_scene','_vce_asr_overlaps_scene','_vce_asr_unassigned_timing','transcript_for_scene','_join_timed_text','_inside_scene','_union_duration','compute_audio_features_for_scene'}
def run(*args):
    return subprocess.check_output([FFMPEG,'-nostdin','-v','error',*map(str,args)],stderr=subprocess.PIPE)
def ast_helpers():
    p=ROOT/'VideoContextEngine_v3.19.py'
    nodes=[n for n in ast.parse(p.read_text()).body if getattr(n,'name',None) in NAMES]
    if {n.name for n in nodes}!=NAMES:raise ValueError('exact named helpers unavailable')
    env=dict(globals(),_vce_which_binary=shutil.which,_vce_bounded_timeout_seconds=lambda *a:a[1],_VCE_FFPROBE_PTS_TOLERANCE_SECONDS=2e-6)
    exec(compile(ast.Module(nodes,type_ignores=[]),str(p),'exec'),env);return env
@unittest.skipUnless(FFMPEG and FFPROBE,'ordinary ffmpeg tools required')
class SourceTimeline(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.t=tempfile.TemporaryDirectory(prefix='standalone-single-clock-');cls.addClassCleanup(cls.t.cleanup);r=Path(cls.t.name)
        cls.vfr=r/'source.mkv';cls.proxy=r/'derived.mp4';cls.bad=r/'bad.mp4';cls.short=r/'short.mp4'
        run('-f','lavfi','-i','testsrc2=size=64x64:rate=10:duration=1.5','-f','lavfi','-i','anullsrc=r=16000:cl=mono:d=2','-f','lavfi','-i','anullsrc=r=16000:cl=mono:d=1','-filter_complex',"[0:v]select='not(mod(n,3))+eq(n,4)',setpts=PTS+0.7/TB[v];[1:a]asetpts=PTS+0.2/TB[a0];[2:a]asetpts=PTS+0.9/TB[a1]",'-map','[v]','-map','[a0]','-map','[a1]','-fps_mode:v','vfr','-c:v','libx264','-pix_fmt','yuv420p','-c:a','pcm_s16le',cls.vfr)
        run('-copyts','-start_at_zero','-i',cls.vfr,'-map','0:v:0','-map','0:a:1','-c:v','libx264','-threads','1','-fps_mode','vfr','-c:a','aac',cls.proxy)
        run('-i',cls.vfr,'-map','0:v:0','-vf','setpts=2*PTS','-fps_mode','vfr','-c:v','libx264','-threads','1',cls.bad)
        run('-i',cls.vfr,'-map','0:v:0','-frames:v','2','-c:v','libx264','-threads','1',cls.short)
        cls.negative=r/'negative.mkv';cls.negative_proxy=r/'negative-proxy.mp4'
        run('-copyts','-f','lavfi','-i','testsrc2=s=64x48:r=4:d=1.5','-f','lavfi','-i','anullsrc=r=16000:cl=mono:d=2','-vf','setpts=PTS-0.25/TB','-af','asetpts=PTS-0.5/TB','-c:v','libx264','-threads','1','-c:a','pcm_s16le','-avoid_negative_ts','disabled',cls.negative)
        run('-copyts','-start_at_zero','-i',cls.negative,'-map','0:v:0','-map','0:a:0','-c:v','libx264','-threads','1','-c:a','aac',cls.negative_proxy)
        cls.multi=r/'two-video-two-audio.mkv'
        run('-f','lavfi','-i','testsrc2=s=64x48:r=4:d=1','-f','lavfi','-i','testsrc2=s=48x64:r=5:d=1',
            '-f','lavfi','-i','anullsrc=r=16000:cl=mono:d=1',
            '-itsoffset','0.7','-f','lavfi','-i','anullsrc=r=16000:cl=mono:d=0.5',
            '-map','0:v:0','-map','1:v:0','-map','2:a:0','-map','3:a:0',
            '-c:v','libx264','-threads','1','-c:a','pcm_s16le',cls.multi)
        cls.late=r/'late.mkv'
        run('-f','lavfi','-i','color=c=red:s=32x32:r=4:d=1','-f','lavfi','-i','anullsrc=r=8000:cl=mono:d=24','-filter:v','setpts=PTS+21/TB','-map','0:v:0','-map','1:a:0','-c:v','libx264','-pix_fmt','yuv420p','-threads','1','-c:a','aac','-fps_mode','vfr',cls.late)
        cls.env=ast_helpers()
    def points(self,path,mapping):
        anchors=[];witness=[];indices=[]
        self.env['detect_scenes'](str(path),1.,.5,100.,source_presentation=mapping,
                                 source_index_out=indices,decoder_anchor_out=anchors,presentation_witness_out=witness)
        r=self.env['TimestampVideoReader'](str(path),indices[0] if indices else None,source_presentation=mapping,
            decoder_anchor=anchors[0],presentation_witness=witness[0] if witness else None);out=[]
        try:
            while (item:=r._next()) is not None:out.append(item[0])
        finally:r.release()
        return out
    def paired(self,original,proxy):
        t=self.env['_vce_video_timeline'](str(original));mapping=(str(original),t)
        a=self.points(original,mapping);b=self.points(proxy,mapping)
        self.assertEqual(len(a),len(b))
        for x,y in zip(a,b):self.assertAlmostEqual(x,y,places=7)
        anchors=[];witness=[];indices=[]
        sc=self.env['detect_scenes'](str(proxy),1.,.5,100.,source_presentation=mapping,source_index_out=indices,decoder_anchor_out=anchors,presentation_witness_out=witness)
        self.assertEqual(indices,[]) # no original-pixel identity claimed for proxy
        self.assertEqual(len(witness),1)
        fast=self.env['_vce_detect_scenes_fast'](str(proxy),1.,.5,100.,source_presentation=mapping,source_index_out=[])
        self.assertEqual(sc,fast)
        reader=self.env['TimestampVideoReader'](str(proxy),source_presentation=mapping,decoder_anchor=anchors[0],presentation_witness=witness[0])
        try:
            frames=self.env['sample_keyframes_for_scene'](reader,sc[0],64,1)
            self.assertTrue(frames)
            self.assertTrue(any(abs(frames[0]['frame_pts']-x)<1e-7 for x in a))
            self.assertNotIn('source_pts',frames[0])
            self.assertEqual(self.env['sample_keyframes_for_scene'](reader,{'start':5.,'end':6.,'audio_only':True},64,1),[])
        finally:reader.release()
        return a,t
    def test_vfr_source_proxy(self):
        points,t=self.paired(self.vfr,self.proxy)
        self.assertEqual(len(points),6);self.assertAlmostEqual(float(t['presentation_source'].origin),.2)
    def test_negative_source_proxy(self):
        points,t=self.paired(self.negative,self.negative_proxy)
        self.assertEqual(t['origin'],-.5);self.assertEqual(points,[.5,.75,1.,1.25,1.5,1.75])
    def test_explicit_audio_only_ignores_ambiguous_video_identity(self):
        with self.assertRaises(ValueError):
            self.env['_vce_video_timeline'](str(self.multi))
        t=self.env['_vce_video_timeline'](str(self.multi),audio_only=True)
        source=t['presentation_source']
        self.assertTrue(t['video_unavailable']);self.assertIsNone(source.video_index)
        self.assertEqual(source.audio_index(0),2);self.assertEqual(source.audio_index(1),3)
        with clocked_audio(FFMPEG,self.multi,source,ordinal=1,check_cancelled=lambda:None,
                           expected_snapshot=t['source_snapshot'],scratch=self.multi.parent) as (wav,observed,count,packet_end):
            with wave.open(str(wav),'rb') as f:self.assertEqual(f.getnframes(),count)
            self.assertEqual(observed.classify(0,Fraction(1,2)),'absent')
            self.assertEqual(observed.classify(Fraction(7,10),Fraction(4,5)),'covered')
        self.assertFalse(wav.exists())
    def test_late_first_actual_frame_not_nominal_stream_start(self):
        t=self.env['_vce_video_timeline'](str(self.late));mapping=(str(self.late),t)
        anchors=[];witness=[];indices=[]
        scenes=self.env['detect_scenes'](str(self.late),1.,.5,10.,source_presentation=mapping,
            source_index_out=indices,decoder_anchor_out=anchors,presentation_witness_out=witness)
        self.assertEqual(anchors,[21.]);self.assertEqual(scenes[0],{'start':0.,'end':21.,'first_display_pts':21.})
        self.assertEqual(scenes[1]['start'],21.)
        reader=self.env['TimestampVideoReader'](str(self.late),indices[0],
            source_presentation=mapping,decoder_anchor=anchors[0],presentation_witness=witness[0])
        try:
            self.assertEqual(self.env['sample_keyframes_for_scene'](reader,scenes[0],32,1),[])
            frames=self.env['sample_keyframes_for_scene'](reader,scenes[1],32,1)
            self.assertTrue(frames);self.assertGreaterEqual(frames[0]['frame_pts'],21.)
        finally:reader.release()
    def test_exact_short_gap_audio_clocked_wav(self):
        r=self.multi.parent;raw=[0]*3200;raw[100]=12345;raw[1700]=-12345
        original=struct.pack('<3200h',*raw);input_path=r/'impulse.raw';input_path.write_bytes(original)
        for gap in (0,800,1600,3200):
            with self.subTest(gap_samples=gap):
                p=r/f'gap-{gap}.mka'
                run('-f','s16le','-ar','16000','-ac','1','-i',input_path,'-af',f"asetnsamples=n=1600:p=0,asetpts=PTS+if(gte(N\,1600)\,{gap}\,0)",'-c:a','pcm_s16le',p)
                t=self.env['_vce_video_timeline'](str(p),audio_only=True)
                with clocked_audio(FFMPEG,p,t['presentation_source'],check_cancelled=lambda:None,
                        expected_snapshot=t['source_snapshot'],ffprobe=FFPROBE,metadata_timeout=45,scratch=r) as (wav,observed,count,packet_end):
                    with wave.open(str(wav),'rb') as f:actual=f.readframes(f.getnframes())
                    self.assertEqual(count,3200+gap)
                    self.assertEqual(actual,original[:3200]+bytes(gap*2)+original[3200:])
                    self.assertEqual(observed.missing,((Fraction(1,10),Fraction(1600+gap,16000)),) if gap else ())
                    self.assertEqual(packet_end,Fraction(3200+gap,16000))
                self.assertFalse(wav.exists())
    def test_stale_source_snapshot_rejected_before_pcm(self):
        copy=self.multi.with_name('changed-own-synthetic.mkv')
        shutil.copyfile(self.multi,copy)
        t=self.env['_vce_video_timeline'](str(copy),audio_only=True)
        st=copy.stat();os.utime(copy,ns=(st.st_atime_ns,st.st_mtime_ns+1000000000))
        with self.assertRaisesRegex(ValueError,"changed before"):
            with clocked_audio(FFMPEG,copy,t['presentation_source'],ordinal=0,
                               check_cancelled=lambda:None,expected_snapshot=t['source_snapshot']):
                self.fail('stale source was decoded')
    def test_wrong_or_short_proxy(self):
        t=self.env['_vce_video_timeline'](str(self.vfr));mapping=(str(self.vfr),t)
        for q in (self.bad,self.short):
            with self.subTest(q=q):
                with self.assertRaises(VideoTimelineError):
                    self.env['detect_scenes'](str(q),1.,.5,100.,source_presentation=mapping)
class Provenance(unittest.TestCase):
    def test_absent_mixed_words(self):
        observed=ObservedAudioMap(Fraction(1,1000));observed.add(0,16000,16000);observed.add(2,16000,16000)
        segments=[{'start':1.2,'end':1.8,'text':'absent'},
                  {'start':.5,'end':2.5,'text':'alpha invented omega',
                   'words':[{'start':.5,'end':.7,'word':'alpha'},
                            {'start':1.2,'end':1.4,'word':'invented'},
                            {'start':2.2,'end':2.4,'word':'omega'}]}]
        out,diag=accept_audio_segments(segments,observed,48000)
        self.assertEqual([x['text'] for x in out],['alpha omega'])
        self.assertEqual([x['word'] for x in out[0]['words']],['alpha','omega'])
        self.assertEqual(diag['absent_segments'],[['1.2','1.8']])
        self.assertEqual(diag['absent_words'],[['1.2','1.4']])
        self.assertTrue(diag['mixed_or_unknown_segments'])
        self.assertEqual(segments[1]['words'][1]['start'],1.2)
        env=ast_helpers();scene={'start':0.,'end':3.}
        self.assertEqual(env['transcript_for_scene'](scene,out),'alpha omega')
        features=env['compute_audio_features_for_scene'](scene,out)
        self.assertAlmostEqual(features['speech_duration'],.4)
        self.assertIsNone(features['silence_ratio']);self.assertEqual(features['timing_basis'],'word_timing_lower_bound')
    def test_ambiguous_raw_text_not_falsely_reconstructed(self):
        observed=ObservedAudioMap(Fraction(1,1000));observed.add(0,16000,16000);observed.add(2,16000,16000)
        segment={'start':.5,'end':2.5,'text':'alpha extra invented omega',
                 'words':[{'start':.5,'end':.7,'word':'alpha'},
                          {'start':1.2,'end':1.4,'word':'invented'},
                          {'start':2.2,'end':2.4,'word':'omega'}]}
        out,diag=accept_audio_segments([segment],observed,48000)
        self.assertEqual(out[0]['text'],'alpha omega')
        self.assertEqual(diag['unverified_raw_segments'][0]['text'],segment['text'])
    def test_mixed_untimed_text_retained_without_gap_duration(self):
        observed=ObservedAudioMap(Fraction(1,1000));observed.add(0,16000,16000);observed.add(2,16000,16000)
        segment={'start':.5,'end':2.5,'text':'mixed unsure'}
        out,diag=accept_audio_segments([segment],observed,48000)
        env=ast_helpers();scene={'start':0.,'end':3.}
        self.assertEqual(env['transcript_for_scene'](scene,out),'')
        self.assertEqual(env['_vce_asr_unassigned_timing']([scene],out)[0]['untimed_text'],'mixed unsure')
        features=env['compute_audio_features_for_scene'](scene,out)
        self.assertEqual(features['speech_duration'],0.);self.assertIsNone(features['silence_ratio'])
    def test_mixed_word_midpoint_in_proven_gap_is_unassigned(self):
        observed=ObservedAudioMap(Fraction(1,1000));observed.add(0,16000,16000);observed.add(2,16000,16000)
        row={'start':.9,'end':2.1,'text':'mixed','words':[{'start':.9,'end':2.1,'word':'mixed'}]}
        out,_=accept_audio_segments([row],observed,48000);env=ast_helpers()
        scenes=[{'start':i,'end':i+1} for i in range(3)]
        self.assertEqual([env['transcript_for_scene'](scene,out) for scene in scenes],['','',''])
        self.assertIsNone(out[0]['words'][0]['start'])
        unassigned=env['_vce_asr_unassigned_timing'](scenes,out)
        self.assertEqual(unassigned[0]['untimed_text'],'mixed')
        self.assertEqual(unassigned[0]['affected_scene_indices'],[0,1,2])
        features=env['compute_audio_features_for_scene'](scenes[1],out)
        self.assertEqual(features['speech_duration'],0.);self.assertIsNone(features['silence_ratio'])
    def test_midpoint_uses_actual_downstream_word_coordinates(self):
        observed=ObservedAudioMap(Fraction(1,1000));observed.add(0,16000,16000);observed.add(Fraction(21,20),16000,16000)
        # Standalone retains raw word times, unlike canonical's ms projection.
        # Test the raw and the actually rounded input as distinct cases.
        def run_word(left,right):
            row={'start':left,'end':right,'text':'edge','words':[{'start':left,'end':right,'word':'edge'}]}
            return accept_audio_segments([row],observed,32800)[0][0]
        self.assertEqual(run_word(.8999,1.1)['words'][0]['start'],.8999)
        self.assertIsNone(run_word(.9,1.1)['words'][0]['start'])
    def test_real_overlap_not_timed_as_exact_speech(self):
        observed=ObservedAudioMap(Fraction(1,1000));observed.add(0,16000,16000);observed.add(.95,16000,16000)
        row={'start':.96,'end':.98,'text':'conflict','words':[{'start':.96,'end':.98,'word':'conflict'}]}
        out,diag=accept_audio_segments([row],observed,31200)
        self.assertEqual(out[0]['text'],'conflict');self.assertIsNone(out[0]['words'][0]['start'])
        self.assertTrue(diag['overlap_uncertain'])
    def test_active_caller_source_wiring(self):
        tree=ast.parse((ROOT/'VideoContextEngine_v3.19.py').read_text())
        defs={n.name:n for n in tree.body if isinstance(n,(ast.FunctionDef,ast.AsyncFunctionDef,ast.ClassDef))}
        caller=defs['analyze_video'];calls=[n for n in ast.walk(caller) if isinstance(n,ast.Call)]
        model=[n for n in calls if any(isinstance(a,ast.Attribute) and a.attr=='transcribe' for a in n.args)]
        self.assertEqual(len(model),1)
        self.assertTrue(any(isinstance(a,ast.Call) and isinstance(a.func,ast.Name) and a.func.id=='str' and isinstance(a.args[0],ast.Name) and a.args[0].id=='audio_wav' for a in model[0].args))
        for name in ('detect_scenes','_vce_detect_scenes_fast','sample_keyframes_for_scene'):
            self.assertNotIn('CAP_PROP_POS_MSEC',ast.unparse(defs[name]));self.assertNotIn('CAP_PROP_FPS',ast.unparse(defs[name]))
        self.assertNotIn('CAP_PROP_POS_FRAMES',ast.unparse(caller))
        self.assertIn('source_presentation=source_presentation',ast.unparse(caller))
if __name__=='__main__':unittest.main(verbosity=2)

import os,re,json,time,uuid,asyncio,subprocess,tempfile,shutil,traceback
from pathlib import Path
from threading import Lock
from typing import Any
import boto3,httpx,requests
from fastapi import FastAPI,Header,HTTPException

app=FastAPI(title="AHM Movies Recap Worker",version="1.0.0")
JOBS:dict[str,dict[str,Any]]={}
LOCK=Lock()
MODEL=None

def auth(token):
 expected=os.getenv("RECAP_WORKER_TOKEN","")
 if not expected or token!=expected: raise HTTPException(401,"Unauthorized worker request.")
def save_job(job_id, job):
 body=json.dumps(job,ensure_ascii=False).encode("utf-8")
 try:
  store().put_object(Bucket=os.environ["R2_BUCKET"],Key=f"jobs/{job_id}.json",Body=body,ContentType="application/json")
 except Exception as exc:
  print("JOB_STATE_SAVE_FAILED",job_id,type(exc).__name__,str(exc)[:500],flush=True)
  raise RuntimeError(f"Could not save job state to R2: {type(exc).__name__}: {str(exc)[:300]}") from exc
def load_job(job_id,refresh=False):
 if not refresh:
  with LOCK:
   cached=JOBS.get(job_id)
  if cached:return cached
 try:
  obj=store().get_object(Bucket=os.environ["R2_BUCKET"],Key=f"jobs/{job_id}.json")
  job=json.loads(obj["Body"].read().decode("utf-8"))
  with LOCK:JOBS[job_id]=job
  return job


 except Exception as exc:
  print("JOB_STATE_LOAD_FAILED",job_id,type(exc).__name__,str(exc)[:500],flush=True)
  raise RuntimeError(f"Could not load job state from R2: {type(exc).__name__}: {str(exc)[:300]}") from exc
def update(job_id,**values):
 with LOCK:
  if job_id in JOBS:
   JOBS[job_id].update(values)
   snapshot=dict(JOBS[job_id])
  else:snapshot=None
 if snapshot:save_job(job_id,snapshot)
def run(cmd):
 r=subprocess.run(cmd,stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True)
 if r.returncode:raise RuntimeError((r.stderr or r.stdout)[-2200:])
 return r.stdout
def store():
 required=["R2_ACCOUNT_ID","R2_ACCESS_KEY_ID","R2_SECRET_ACCESS_KEY","R2_BUCKET"]
 missing=[name for name in required if not os.getenv(name) or not os.getenv(name).strip()]
 if missing:
  raise RuntimeError("R2 storage environment is incomplete: "+", ".join(missing))
 # Accept either the bare Cloudflare account ID or its R2 endpoint/hostname.
 # This avoids botocore ValueError when a dashboard URL was pasted into the ID field.
 account=os.environ["R2_ACCOUNT_ID"].strip()
 account=account.removeprefix("https://").removeprefix("http://").strip("/")
 account=account.removesuffix(".r2.cloudflarestorage.com")
 if "/" in account:
  account=account.split("/",1)[0]
 if not re.fullmatch(r"[a-fA-F0-9]{32}",account):
  raise RuntimeError("R2_ACCOUNT_ID must be the 32-character Cloudflare account ID (not an API token or bucket URL).")
 return boto3.client(
  "s3",
  endpoint_url=f"https://{account}.r2.cloudflarestorage.com",
  aws_access_key_id=os.environ["R2_ACCESS_KEY_ID"].strip(),
  aws_secret_access_key=os.environ["R2_SECRET_ACCESS_KEY"].strip(),
  region_name="auto",
 )
def whisper():
 global MODEL
 if MODEL is None:
  # Load the heavy Whisper runtime only when a movie job actually needs transcription.
  from faster_whisper import WhisperModel
  MODEL=WhisperModel(os.getenv("WHISPER_MODEL","small"),device=os.getenv("WHISPER_DEVICE","cpu"),compute_type=os.getenv("WHISPER_COMPUTE_TYPE","int8"))
 return MODEL
def transcribe(path,words=False):
 segments,info=whisper().transcribe(str(path),beam_size=3,vad_filter=True,word_timestamps=words)
 out=[]
 for s in segments:
  row={"start":float(s.start),"end":float(s.end),"text":s.text.strip()}
  if words:row["words"]=[{"word":w.word.strip(),"start":float(w.start),"end":float(w.end)} for w in (s.words or []) if w.word.strip()]
  out.append(row)
 return out,info.language
async def transcribe_movie(path,duration,job_id):
 key=os.getenv("GROQ_API_KEY","")
 chunk_seconds=600
 async def local_chunked():
  chunk_dir=path.parent/"local-whisper-chunks";chunk_dir.mkdir(parents=True,exist_ok=True)
  local_rows=[];language="unknown"
  starts=list(range(0,int(duration),chunk_seconds)) or [0]
  for index,start in enumerate(starts):
   chunk=chunk_dir/f"local_{index:03}.wav"
   length=min(chunk_seconds,duration-start)
   run(["ffmpeg","-y","-ss",str(start),"-t",str(length),"-i",str(path),"-vn","-ac","1","-ar","16000","-c:a","pcm_s16le",str(chunk)])
   rows,detected=await asyncio.to_thread(transcribe,chunk)
   if detected:language=detected
   for row in rows:
    a=max(0.0,start+float(row["start"]));b=min(duration,start+float(row["end"]))
    if b>a:local_rows.append({"start":a,"end":b,"text":row["text"]})
   update(job_id,stage=f"Local Whisper · audio section {index+1}/{len(starts)}",progress=12+int((index+1)/len(starts)*20))
  local_rows.sort(key=lambda item:item["start"])
  return local_rows,language
 if not key or os.getenv("TRANSCRIBE_PROVIDER","groq").lower()=="local":
  return await local_chunked()
 starts=list(range(0,int(duration),chunk_seconds))
 if not starts:starts=[0]
 chunk_dir=path.parent/"groq-audio-chunks";chunk_dir.mkdir(parents=True,exist_ok=True)
 rows=[];detected="unknown"
 url=os.getenv("LLM_BASE_URL","https://api.groq.com/openai/v1").rstrip("/")+"/audio/transcriptions"
 def send_transcription(chunk,data):
  with chunk.open("rb") as audio_file:
   return requests.post(url,headers={"Authorization":f"Bearer {key}"},data=data,files={"file":(chunk.name,audio_file,"audio/mpeg")},timeout=(30,300))
 try:
  for index,start in enumerate(starts):
   chunk=chunk_dir/f"audio_{index:03}.mp3"
   length=min(chunk_seconds,duration-start)
   run(["ffmpeg","-y","-ss",str(start),"-t",str(length),"-i",str(path),"-vn","-ac","1","-ar","16000","-b:a","48k",str(chunk)])
   data=[("model","whisper-large-v3-turbo"),("response_format","verbose_json"),("timestamp_granularities[]","segment"),("temperature","0")]
   for attempt in range(6):
    response=await asyncio.to_thread(send_transcription,chunk,data)
    if response.status_code in (429,500,502,503,504) and attempt<5:
     retry=response.headers.get("retry-after")
     try:delay=max(1,min(60,float(retry))) if retry else min(30,2**attempt*2)
     except ValueError:delay=min(30,2**attempt*2)
     await asyncio.sleep(delay)
     continue
    response.raise_for_status()
    result=response.json()
    detected=result.get("language",detected)
    for segment in result.get("segments",[]):
     text_value=str(segment.get("text","")).strip()
     if not text_value:continue
     a=max(0.0,start+float(segment.get("start",0)))
     b=min(duration,start+float(segment.get("end",0)))
     if b>a:rows.append({"start":a,"end":b,"text":text_value})
    break
   else:raise RuntimeError("Groq transcription retry limit reached.")
   update(job_id,stage=f"Transcribing full movie · audio section {index+1}/{len(starts)}",progress=12+int((index+1)/len(starts)*20))
  if len(rows)>=5:
   rows.sort(key=lambda item:item["start"])
   return rows,detected
  raise RuntimeError("Groq returned too little movie dialogue.")
 except Exception as error:
  update(job_id,stage="Remote transcription unavailable · using local Whisper",progress=12)
  print("GROQ_TRANSCRIPTION_FALLBACK",job_id,type(error).__name__,str(error)[:1200],flush=True)
  traceback.print_exc()
  update(job_id,stage="Using local Whisper transcription",progress=12)
  return await local_chunked()
async def ask(prompt,system="You are a faithful movie-story analyst. Never invent events.",schema_name="movie_section",schema=None,max_completion_tokens=2048):
 key=os.getenv("GROQ_API_KEY")
 if not key:raise RuntimeError("GROQ_API_KEY is missing from the worker environment.")
 url=os.getenv("LLM_BASE_URL","https://api.groq.com/openai/v1").rstrip("/")+"/chat/completions"
 primary=os.getenv("LLM_MODEL","openai/gpt-oss-20b").strip() or "openai/gpt-oss-20b"
 fallback=os.getenv("LLM_TEXT_FALLBACK_MODEL","openai/gpt-oss-120b").strip() or "openai/gpt-oss-120b"
 if not isinstance(schema,dict) or not schema:raise RuntimeError("A strict JSON schema is required for recap generation.")
 models=[]
 alternate=os.getenv("LLM_ALTERNATE_MODEL","qwen/qwen3.8-27b").strip() or "qwen/qwen3.8-27b"
 for candidate in (primary,alternate,fallback):
  if candidate and candidate not in models:models.append(candidate)
 last_error=None
 schema_instruction=" Follow this JSON schema exactly and return one JSON object only: "+json.dumps(schema,separators=(",",":"),ensure_ascii=False)
 async with httpx.AsyncClient(timeout=300) as client:
  for model in models:
   model_daily_limited=False
   # Some Groq model deployments reject strict json_schema with an opaque
   # json_validate_failed response. Retry that same model in JSON-object mode,
   # then use the configured fallback model if necessary. Validate locally.
   for output_mode in ("json_schema","json_object"):
    token_budget=max(512,min(8192,int(max_completion_tokens)))
    for attempt in range(4):
     response_format=({"type":"json_schema","json_schema":{"name":schema_name,"strict":True,"schema":schema}} if output_mode=="json_schema" else {"type":"json_object"})
     payload={"model":model,"temperature":0.2,"max_completion_tokens":token_budget,"response_format":response_format,"messages":[{"role":"system","content":system+schema_instruction+" Do not add markdown fences or commentary."},{"role":"user","content":prompt}]}
     if model.startswith("openai/gpt-oss-") or model.startswith("openai/gpt-oss/"):
      payload["reasoning_effort"]=os.getenv("LLM_REASONING_EFFORT","medium")
      payload["reasoning_format"]="hidden"
     elif model.startswith("qwen/"):
      payload["reasoning_effort"]=os.getenv("LLM_FALLBACK_REASONING_EFFORT","none")
     try:
      r=await client.post(url,headers={"Authorization":f"Bearer {key}"},json=payload)
      if r.status_code==400:
       detail=r.text[:1600]
       print("GROQ_STRUCTURED_OUTPUT_BAD_REQUEST",model,schema_name,output_mode,"attempt",attempt+1,detail,flush=True)
       last_error=RuntimeError(f"Groq rejected recap generation with {model} ({output_mode}, HTTP 400): {detail}")
       lower=detail.lower()
       if output_mode=="json_schema" and ("json_validate_failed" in lower or "failed to validate json" in lower or "json_schema" in lower):
        break
       if ("max_completion_tokens" in lower or "completion tokens" in lower or "output was truncated" in lower) and token_budget<8192:
        token_budget=min(8192,token_budget*2)
        continue
       break
      if r.status_code in (429,500,502,503,504):
       if r.status_code==429:
        try:rate_error=r.json().get("error",{})
        except Exception:rate_error={}
        rate_message=str(rate_error.get("message",""))
        if "tokens per day" in rate_message.lower() or "tpd" in rate_message.lower():
         last_error=RuntimeError(f"Groq daily token allowance reached for {model} ({schema_name}): {rate_message[:700]}")
         model_daily_limited=True
         print("GROQ_MODEL_DAILY_LIMIT_SKIP",model,schema_name,flush=True)
         break
       if attempt<3:
        retry=r.headers.get("retry-after")
        try:delay=max(1,min(900,float(retry))) if retry else min(60,5*(2**attempt))
        except (ValueError,TypeError):delay=min(60,5*(2**attempt))
        print("GROQ_RECAP_RETRY",model,schema_name,"status",r.status_code,"wait",int(delay),flush=True)
        await asyncio.sleep(delay)
        continue
       last_error=RuntimeError(f"Groq temporary failure for {model} ({schema_name}): {r.text[:1000]}")
       break
      r.raise_for_status()
      message=r.json()["choices"][0]["message"]
      raw=(message.get("content") or "").strip()
      if not raw:raise ValueError(f"Groq returned empty JSON from {model} ({output_mode}).")
      parsed=json.loads(raw)
      if not isinstance(parsed,dict):raise ValueError("Groq structured response was not a JSON object.")
      print("GROQ_STRUCTURED_OUTPUT_SUCCESS",model,schema_name,output_mode,flush=True)
      return parsed
     except (httpx.RequestError,httpx.HTTPStatusError,ValueError,KeyError,IndexError) as exc:
      last_error=exc
      print("GROQ_RECAP_ATTEMPT_FAILED",model,schema_name,output_mode,type(exc).__name__,str(exc)[:500],flush=True)
      break
    if model_daily_limited:
     break
    if output_mode=="json_schema" and last_error:
     print("GROQ_RECAP_SWITCHING_TO_JSON_OBJECT",model,schema_name,flush=True)
   if model_daily_limited:
    print("GROQ_SWITCHING_AFTER_DAILY_LIMIT",model,schema_name,flush=True)
    continue
   print("GROQ_SWITCHING_RECAP_MODEL",model,schema_name,flush=True)
 if last_error:raise last_error
 raise RuntimeError("Groq is temporarily unavailable after structured-output retries.")

async def build_visual_timeline(movie,duration):
 # Sample the whole movie, then pack six timestamped frames into one contact sheet.
 # One sheet per request cuts image-token use dramatically versus sending every frame separately.
 key=os.getenv("GROQ_API_KEY","")
 if not key:
  print("AHM_VISUAL_TIMELINE_SKIPPED","missing GROQ_API_KEY",flush=True)
  return []
 directory=Path(tempfile.mkdtemp(prefix="ahm-visual-index-"))
 frame_cap=72
 cells_per_sheet=6
 interval=max(8.0,float(duration)/frame_cap)
 pattern=directory/"frame_%04d.jpg"
 try:
  run(["ffmpeg","-y","-i",str(movie),"-vf",f"fps=1/{interval:.4f},scale=384:-1","-frames:v",str(frame_cap),"-q:v","7",str(pattern)])
  frames=sorted(directory.glob("frame_*.jpg"))
  if not frames:
   print("AHM_VISUAL_TIMELINE_EMPTY",flush=True)
   return []
  import base64
  timeline=[]
  model=os.getenv("VISUAL_MODEL","qwen/qwen3.8-27b").strip() or "qwen/qwen3.8-27b"
  stop_after_rate_limit=False
  for offset in range(0,len(frames),cells_per_sheet):
   batch=frames[offset:offset+cells_per_sheet]
   sheet=directory/f"sheet_{offset//cells_per_sheet:03}.jpg"
   run(["ffmpeg","-y","-framerate","1","-start_number",str(offset+1),"-i",str(pattern),
        "-frames:v",str(len(batch)),"-vf","tile=3x2:nb_frames=6:padding=8:margin=8:color=black",
        "-q:v","4",str(sheet)])
   if not sheet.exists() or sheet.stat().st_size<1000:
    print("AHM_VISUAL_CONTACT_SHEET_FAILED",offset,flush=True)
    continue
   mapping=[{"cell":j,"timestamp":round((offset+j)*interval,1)} for j in range(len(batch))]
   content=[
    {"type":"text","text":"You are analysing a movie contact sheet. It contains six chronological cells in a 3-column by 2-row grid. Read cells left-to-right, then top-to-bottom. Describe each cell separately. Return JSON only: {\"frames\":[{\"index\":0,\"description\":\"specific visible people, actions, objects and setting; do not infer unseen events\"}]}. Include one entry for every readable cell, with local cell index 0-5. Focus on visible actions, not guesses."},
    {"type":"text","text":"CELL-TO-TIMESTAMP MAP (seconds): "+json.dumps(mapping)}
   ]
   content.append({"type":"image_url","image_url":{"url":"data:image/jpeg;base64,"+base64.b64encode(sheet.read_bytes()).decode("ascii")}})
   payload={"model":model,"temperature":0,"max_completion_tokens":1100,"messages":[{"role":"user","content":content}]}
   try:
    async with httpx.AsyncClient(timeout=120) as client:
     response=await client.post(os.getenv("LLM_BASE_URL","https://api.groq.com/openai/v1").rstrip("/")+"/chat/completions",
      headers={"Authorization":f"Bearer {key}"},json=payload)
    if response.status_code==429:
     retry=response.headers.get("retry-after")
     try:delay=max(5,min(120,float(retry))) if retry else 30
     except (ValueError,TypeError):delay=30
     print("AHM_VISUAL_TIMELINE_RATE_LIMIT","sheet",offset//cells_per_sheet,"wait",int(delay),flush=True)
     await asyncio.sleep(delay)
     async with httpx.AsyncClient(timeout=120) as client:
      response=await client.post(os.getenv("LLM_BASE_URL","https://api.groq.com/openai/v1").rstrip("/")+"/chat/completions",
       headers={"Authorization":f"Bearer {key}"},json=payload)
     if response.status_code==429:
      print("AHM_VISUAL_TIMELINE_STOPPING_AFTER_429","sheet",offset//cells_per_sheet,flush=True)
      stop_after_rate_limit=True
      break
    response.raise_for_status()
    raw=response.json()["choices"][0]["message"]["content"]
    match=re.search(r"\{.*\}",raw,re.S)
    data=json.loads(match.group(0) if match else raw)
    for item in data.get("frames",[]):
     try:index=int(item.get("index",-1))
     except (TypeError,ValueError):continue
     if 0<=index<len(batch):
      description=str(item.get("description","")).strip()
      if description:
       timeline.append({"timestamp":mapping[index]["timestamp"],"visual":description[:240]})
    print("AHM_VISUAL_CONTACT_SHEET_ANALYSED","sheet",offset//cells_per_sheet,"cells",len(batch),"descriptions",len(data.get("frames",[])),flush=True)
   except Exception as exc:
    print("AHM_VISUAL_TIMELINE_BATCH_FAILED","sheet",offset//cells_per_sheet,type(exc).__name__,str(exc)[:300],flush=True)
    if getattr(locals().get("response",None),"status_code",None)==429:
     stop_after_rate_limit=True
     break
   await asyncio.sleep(2.0)
  timeline.sort(key=lambda item:item["timestamp"])
  print("AHM_VISUAL_TIMELINE_READY","entries",len(timeline),"sampled",len(frames),"sheets",((len(frames)+cells_per_sheet-1)//cells_per_sheet),
       "partial_rate_limit",stop_after_rate_limit,"interval_seconds",round(interval,1),flush=True)
  return timeline
 except Exception as exc:
  print("AHM_VISUAL_TIMELINE_FAILED",type(exc).__name__,str(exc)[:300],flush=True)
  return []
 finally:
  shutil.rmtree(directory,ignore_errors=True)

# Story director v2: visual evidence is now included in factual story reconstruction.
async def plan_recap(rows,duration,settings,visual_timeline=None):
 chunks=[];buf=[];size=0
 for row in rows:
  line=f"[{row['start']:.1f}-{row['end']:.1f}] {row['text']}"
  if size+len(line)>9500 and buf:chunks.append("\n".join(buf));buf=[];size=0
  buf.append(line);size+=len(line)
 if buf:chunks.append("\n".join(buf))
 evidence=[]
 for i,chunk in enumerate(chunks):
  section_schema={"type":"object","properties":{"summary":{"type":"string"},"events":{"type":"array","items":{"type":"object","properties":{"timestamp":{"type":"number"},"event":{"type":"string"},"characters":{"type":"array","items":{"type":"string"}}},"required":["timestamp","event","characters"],"additionalProperties":False}}},"required":["summary","events"],"additionalProperties":False}
  data=await ask(f"Summarize chronological section {i+1}/{len(chunks)} of this {duration/60:.1f}-minute movie. Preserve names, causes, motives, reveals and ending clues. Do not invent. Keep the summary under 220 words and return up to 12 important timestamped events with character names. Capture introductions, relationships, decisions, causes, consequences, reversals, reveals and scene-to-scene transitions. Do not skip quiet but plot-important conversations. Use concrete sentences and preserve exact chronological order.\n{chunk}",schema_name="movie_section",schema=section_schema,max_completion_tokens=1100)
  # Keep the final synthesis request compact even for feature-length movies.
  compact_events=[]
  for event in data.get("events",[])[:12]:
   compact_events.append({"timestamp":event.get("timestamp"),"event":str(event.get("event",""))[:360],"characters":event.get("characters",[])[:6]})
  evidence.append({"summary":str(data.get("summary",""))[:1100],"events":compact_events})
 # Give the story writer the actual final 25 minutes, not merely the last few
 # subtitle fragments. Evenly sample the full final-act transcript so long
 # endings remain represented without overwhelming the synthesis prompt.
 final_act_start=max(0.0,float(duration)-1500.0)
 final_act_rows=[x for x in rows if float(x.get("start",0))>=final_act_start]
 if len(final_act_rows)>100:
  step=(len(final_act_rows)-1)/99
  final_act_rows=[final_act_rows[round(i*step)] for i in range(100)]
 ending_text="\n".join(f"[{x['start']:.1f}-{x['end']:.1f}] {x['text']}" for x in final_act_rows)
 final_act_events=[]
 for section in evidence:
  for event in section.get("events",[]):
   try:event_time=float(event.get("timestamp",-1))
   except (TypeError,ValueError):continue
   if event_time>=final_act_start:
    final_act_events.append(event)
 final_act_summary=json.dumps(final_act_events[-36:],ensure_ascii=False)
 # Establish a factual story bible before creative narration.
 story_bible_schema={"type":"object","properties":{"story_summary":{"type":"string"},"characters":{"type":"array","items":{"type":"object","properties":{"name":{"type":"string"},"role":{"type":"string"},"relationships":{"type":"string"},"goal_or_motivation":{"type":"string"}},"required":["name","role","relationships","goal_or_motivation"],"additionalProperties":False}},"chronological_beats":{"type":"array","items":{"type":"object","properties":{"timestamp":{"type":"number"},"event":{"type":"string"},"cause":{"type":"string"},"consequence":{"type":"string"},"characters":{"type":"array","items":{"type":"string"}}},"required":["timestamp","event","cause","consequence","characters"],"additionalProperties":False}},"actual_ending":{"type":"string"},"uncertainties":{"type":"array","items":{"type":"string"}}},"required":["story_summary","characters","chronological_beats","actual_ending","uncertainties"],"additionalProperties":False}
 visual_story_evidence=json.dumps((visual_timeline or [])[:360],ensure_ascii=False)
 story_bible_prompt=("Reconstruct the movie as a factual story bible before writing narration. Use the timestamped transcript analysis as evidence of spoken information, and use the timestamped original-frame descriptions as separate evidence of visible people, places, objects and actions. Cross-check events against nearby visual samples when possible; do not claim that a frame proves an action it does not show. Build chronological plot beats that explain who did what, why they did it when supported, and what consequence followed. Clearly record uncertainty when dialogue or sampled frames do not establish a fact. Identify central characters, relationships, goals and motivations. Include the actual final events and ending, not an earlier climax. Never invent scenes, dialogue, motives, names or outcomes.\nSECTION EVIDENCE: "+json.dumps(evidence,ensure_ascii=False)+"\nTIMESTAMPED VISUAL STORY EVIDENCE: "+visual_story_evidence+"\nFINAL-ACT TRANSCRIPT: "+ending_text+"\nFINAL-ACT EVENTS: "+final_act_summary)
 story_bible=await ask(story_bible_prompt,"You are a careful film story analyst. Reconstruct the actual movie from transcript and timestamped frame evidence. Separate what characters say from what the frames visibly establish. Explain cause and effect, preserve chronology and the real ending, and explicitly record uncertainty. Never guess.",schema_name="movie_story_bible",schema=story_bible_schema,max_completion_tokens=4096)
 print("AHM_STORY_BIBLE_READY","characters",len(story_bible.get("characters",[])),"beats",len(story_bible.get("chronological_beats",[])),"uncertainties",len(story_bible.get("uncertainties",[])),flush=True)
 prompt=f"""Create a faithful, detailed, cinematic movie recap of the WHOLE movie through its actual ending. The STORY BIBLE is the factual source of truth. Use transcript evidence for dialogue, explanations and motivations; use timestamped original-frame evidence to corroborate visible events, character identity, location and objects. Never turn a vague transcript summary into invented action. Follow the STORY BIBLE: keep character identities, relationships, motivations, chronology, causes and consequences consistent. Explain the story clearly using everyday words and everyday spoken English, as a patient storyteller would explain it to a young viewer who has never seen the film. Introduce unfamiliar people naturally and explain why each important choice changes what happens next. Be concrete, not cryptic. Do NOT write a review, abstract commentary, trailer copy, event list or vague teaser. Every scene must tell the viewer what a person actually does, wants, discovers, decides or causes. Start sentences with clear subjects and concrete verbs; avoid abstract labels such as "a new layer of complexity", "looming threats", "things get complicated" or "the situation changes". Do not use trailer-style filler or pretend a vague statement is a plot event.
Explain important characters naturally when they first appear: who they are, how they know one another, what they want, what is troubling them, why they make each important choice, what happens next, and why it matters. When a new person or conflict appears, briefly connect it to what the viewer already knows. Use clear transitions such as 'Meanwhile', 'Because of this', and 'That is when things change' only when they fit. Do not skip the small connecting explanations that make the plot easy to follow. Name only central or recurring characters whose identities matter to understanding the story. Refer to minor or one-scene people by their role or relationship instead of forcing names. Never invent names, events, motives, dialogue, objects or outcomes. Keep important names and relationships consistent. Avoid repetitive information and empty dramatic filler.
Create a complete narration of about 900-1050 words across all three parts, aiming for 5-7 distinct scenes per part when supported. Each scene must contain 2-3 complete, natural spoken sentences, usually 35-55 words total. Every sentence must explain a concrete story action, motive, discovery, decision or consequence. Never output fragments, unfinished clauses, placeholder phrases, abstract filler or captions pretending to be narration. Keep each part below 420 words. If evidence cannot support this length, preserve truth and report the limitation rather than padding. Cover the opening, character introductions, motivations, important transitions, complications, climax and actual resolution. Never omit the final act. Do not invent, pad or repeat events; if the available evidence cannot support the target, explicitly preserve the best truthful story and flag the coverage limitation rather than pretending it is complete. Preserve important cause-and-effect and keep every episode under the 3-minute voice limit. Do not invent events or story anchors. NARRATIVE ORDER IS IMPORTANT: the segments array is the final order viewers will hear. You MAY open with a brief, truthful flash-forward from a powerful later moment to create curiosity, then clearly return to the beginning and explain how events led there. Do not sort narration by movie timestamp; keep the storytelling order you choose. You are the STORY WRITER, not the footage editor: write the narration and a rough transcript-grounded story_anchor for the event being explained. Do NOT choose final shot timestamps, clip durations or visual descriptions. A separate footage director will assign exact footage after the script is complete. Part 1: strong true hook, then setup, important characters, conflict, stakes and a meaningful cliffhanger. Part 2: direct story continuation, discoveries, motives, complications, twists and a turning-point cliffhanger. Part 3: direct continuation, climax, resolution, consequences and the actual ending. Never omit or rush the ending.
Every story_anchor must be grounded in transcript evidence and within 0..{duration:.1f}. These are rough event anchors only, not final footage instructions. The separate footage director must choose the actual shot timestamps from the visual timeline. Narration order may include a truthful flash-forward, so story anchors do not have to increase with narration order. If unsure, state only supported facts.
Return exactly this STORY SCRIPT JSON shape: {{"title":"Movie title","segments":[{{"part":1,"narration":"2-3 clear sentences, about 30-45 words","story_anchor":10,"event":"short plot event"}}]}}. Do not include source_start, source_end or visual fields; those belong to the separate footage director. Keep scenes in the chosen narration order and divide them into three contiguous story episodes with roughly equal story coverage; scene counts may vary naturally.
Language: {settings.get('language','English')}. STORY BIBLE: {json.dumps(story_bible,ensure_ascii=False)}. Transcript evidence: {json.dumps(evidence,ensure_ascii=False)}. TIMESTAMPED VISUAL EVIDENCE FROM ORIGINAL MOVIE FRAMES (use it to establish visible actions, people, locations and objects in the factual story; do not invent actions between sampled frames; do not assign final edit shots here): {json.dumps((visual_timeline or [])[:360],ensure_ascii=False)}. FINAL-ACT TRANSCRIPT (the full final 25 minutes, sampled across the entire window; use this to narrate the climax, resolution and actual last events): {ending_text}. FINAL-ACT CHRONOLOGICAL EVENTS extracted from the full-movie transcript analysis: {final_act_summary}. Part 3 MUST reach the latest supported ending events near {duration:.1f} seconds. Do not end early merely because an earlier conflict feels like a climax. If the movie ending is ambiguous in the transcript, state only what is supported and flag that limitation."""
 recap_schema={"type":"object","properties":{"title":{"type":"string"},"segments":{"type":"array","items":{"type":"object","properties":{"part":{"type":"integer","enum":[1,2,3]},"narration":{"type":"string"},"story_anchor":{"type":"number"},"event":{"type":"string"}},"required":["part","narration","story_anchor","event"],"additionalProperties":False}}},"required":["title","segments"],"additionalProperties":False}
 def collect_valid(items):
  accepted=[]
  for item in items:
   try:
    part=int(item.get("part",1));start=float(item["story_anchor"])
   except (KeyError,TypeError,ValueError):
    continue
   if part in (1,2,3) and 0<=start<duration:
    item["part"]=part
    item["story_anchor"]=start
    # Keep a transcript-grounded fallback until the footage director assigns a shot.
    item["source_start"]=start
    item["source_end"]=min(duration,start+18)
    accepted.append(item)
  return accepted

 result=await ask(prompt,"You are an expert movie recap storyteller. Preserve plot truth, maintain clear story continuity and include the entire ending. Return only the requested structured data.",schema_name="movie_recap",schema=recap_schema,max_completion_tokens=8192)
 segments=result.get("segments",[])
 valid=collect_valid(segments)
 if len(valid)<3:
  print("AHM_RECAP_TIMESTAMP_REPAIR","initial_segments",len(segments),"valid_segments",len(valid),flush=True)
  repair_prompt=prompt+f"""

REPAIR REQUIREMENT: Return a complete, transcript-grounded recap with at least 15 distinct scenes where supported, aiming for 6-9 scenes in each of the three parts and 900-1050 words total. Give Part 3 the actual final-act events and resolution from FINAL MOVIE EVIDENCE. Preserve narration order and story anchors. Never invent or pad; if the transcript lacks evidence, state the limitation."""
  repaired=await ask(repair_prompt,"You are a cinematic movie recap storyteller. Preserve plot truth, the chosen narration order, detailed storytelling, story anchors and actual ending. Return only structured JSON.",schema_name="movie_recap",schema=recap_schema,max_completion_tokens=4096)
  segments=repaired.get("segments",[])
  valid=collect_valid(segments)
  print("AHM_RECAP_TIMESTAMP_REPAIR_RESULT","returned_segments",len(segments),"valid_segments",len(valid),flush=True)
 if len(valid)<3:
  raise RuntimeError(f"The recap model returned only {len(valid)} usable story scenes. At least 3 usable scenes are needed to create three parts.")
 # Preserve the writer's intended narration order. A truthful flash-forward hook
 # may intentionally use footage from later in the movie before the story rewinds.
 # The footage director maps each narration scene to its own source timestamp below.
 # Balance the three contiguous story episodes by narration length, not scene count.
 def assign_balanced_parts(items):
  count=len(items)
  if count<3:
   for index,scene in enumerate(items):
    scene["part"]=index+1
   return
  # Preserve the story writer's intentional cliffhanger boundaries whenever
  # the three parts are already contiguous and non-empty.
  existing_parts=[int(scene.get("part",0)) for scene in items]
  if existing_parts==sorted(existing_parts) and set(existing_parts)=={1,2,3}:
   return
  # If the writer's part labels are malformed, rebalance by narration length.
  weights=[max(1,len(str(scene.get("narration","")).split())) for scene in items]
  prefix=[0]
  for weight in weights:prefix.append(prefix[-1]+weight)
  target=prefix[-1]/3
  best=None
  for first in range(1,count-1):
   for second in range(first+1,count):
    totals=(prefix[first],prefix[second]-prefix[first],prefix[count]-prefix[second])
    score=sum((value-target)**2 for value in totals)
    if best is None or score<best[0]:
     best=(score,first,second)
  _,first,second=best
  for index,scene in enumerate(items):
   scene["part"]=1 if index<first else (2 if index<second else 3)
 assign_balanced_parts(valid)
 counts={p:sum(1 for x in valid if x["part"]==p) for p in (1,2,3)}

 def episode_words(items):
  return {p:sum(len(str(x.get("narration","")).split()) for x in items if int(x.get("part",1))==p) for p in (1,2,3)}
 wc=episode_words(valid)
 total_words=sum(wc.values())
 if len(valid)<15 or total_words<780 or any(counts[p]<5 for p in (1,2,3)):
  # A short draft can technically render but still fail the user's story-coverage
  # goal. Ask for a completeness pass using the same transcript evidence.
  completeness_prompt=prompt+f"""
QUALITY COMPLETENESS PASS: The current draft has {len(valid)} scenes, {total_words} total narration words, per-part scene counts {counts}, and per-part word counts {wc}. This is likely too compressed for a full cinematic recap. Expand it with additional DISTINCT, important, transcript-supported story beats: character introductions and motives, cause-and-effect transitions, discoveries, reversals, consequences, the climax and the actual ending. Aim for 6-9 scenes in each part and 900-1050 total words, while keeping each part below 420 words. Explicitly inspect the FINAL MOVIE EVIDENCE and ensure Part 3 narrates the final-act climax, resolution and consequences. Keep simple natural language and engaging narration. Preserve the current hook and story order where truthful. Do not repeat, pad, invent, or add unsupported events. If evidence is insufficient, report that clearly.
CURRENT DRAFT: {json.dumps({"title":result.get("title","Movie Recap"),"segments":[{"part":x["part"],"narration":x.get("narration",""),"story_anchor":x["story_anchor"],"event":x.get("event","")} for x in valid]},ensure_ascii=False)}"""
  try:
   expanded_result=await ask(completeness_prompt,"You are a meticulous story editor. Improve coverage using only the supplied transcript evidence. Do not invent or pad. Return the complete improved script as structured JSON.",schema_name="movie_recap",schema=recap_schema,max_completion_tokens=8192)
   expanded=collect_valid(expanded_result.get("segments",[]))
   if len(expanded)>=3:
    assign_balanced_parts(expanded)
    expanded_words=episode_words(expanded)
    expanded_counts={p:sum(1 for x in expanded if x["part"]==p) for p in (1,2,3)}
    expanded_total=sum(expanded_words.values())
    safe_parts=all(0<expanded_words[p]<=420 and expanded_counts[p]>0 for p in (1,2,3))
    improved=(len(expanded)>len(valid) or expanded_total>total_words+60)
    if safe_parts and improved:
     valid=expanded
     wc=expanded_words
     counts=expanded_counts
     total_words=expanded_total
     print("AHM_RECAP_COMPLETENESS_PASS_ACCEPTED","scenes",len(valid),"words",total_words,"part_counts",counts,flush=True)
    else:
     print("AHM_RECAP_COMPLETENESS_PASS_KEPT_DRAFT","candidate_scenes",len(expanded),"candidate_words",expanded_total,"candidate_parts",expanded_counts,"safe",safe_parts,flush=True)
   else:
    print("AHM_RECAP_COMPLETENESS_PASS_KEPT_DRAFT","candidate_scenes",len(expanded),flush=True)
  except Exception as exc:
   print("AHM_RECAP_COMPLETENESS_PASS_FAILED",type(exc).__name__,str(exc)[:300],flush=True)
 if any(wc[p]>420 for p in (1,2,3)):
  repair_prompt=prompt+f"""
NARRATION LENGTH REPAIR: Previous episode word totals were {wc}. Keep each episode under 420 words and the 3-minute limit. Aim to preserve 6-9 distinct scenes per part where the transcript supports them. Preserve story facts, narration order, and ending; do not compress the story into only a few scenes."""

  repaired=await ask(repair_prompt,"You are a cinematic movie recap storyteller. Make each episode detailed, understandable and not rushed. Preserve plot facts, narration order, story anchors and actual ending. Return only structured JSON.",schema_name="movie_recap",schema=recap_schema,max_completion_tokens=4096)
  valid=collect_valid(repaired.get("segments",[]))
  if valid:
   assign_balanced_parts(valid)
  wc=episode_words(valid)
  counts={p:sum(1 for x in valid if x["part"]==p) for p in (1,2,3)}
  if any(wc[p]>420 for p in (1,2,3)):
   raise RuntimeError(f"Recap narration exceeds the 3-minute safety limit: words {wc}.")
 # Independent story-editor pass: repair fragments, vague commentary and weak cause/effect.
 editor_schema={"type":"object","properties":{"segments":{"type":"array","items":{"type":"object","properties":{"part":{"type":"integer","enum":[1,2,3]},"narration":{"type":"string"},"story_anchor":{"type":"number"},"event":{"type":"string"}},"required":["part","narration","story_anchor","event"],"additionalProperties":False}}},"required":["segments"],"additionalProperties":False}
 editor_prompt=("Perform a demanding STORY-TRUTH and NATURAL-NARRATION edit. The current draft may contain polished-sounding but empty AI commentary; do not preserve a sentence merely because it sounds cinematic. Every scene must explain a real, identifiable event from this movie. In every sentence, name or clearly identify the person or role doing the action, state the concrete action or discovery, and explain its immediate result or why it changes the situation. Prefer plain spoken English that a first-time viewer can follow without seeing the footage. Explain who people are and how they are connected before relying on their names or pronouns. Preserve the exact supported plot facts, character relationships, motives, chronology, twists, genuine cliffhanger boundaries and actual ending.\n\nSTRICTLY FORBIDDEN: vague trailer language or abstract summaries such as 'the urgency builds', 'a looming showdown', 'a new layer of complexity', 'the stakes rise', 'danger escalates', 'things take a turn', 'signals trouble', 'underscoring the personal stakes', 'a web of secrets', or any similar sentence that does not say what a character actually does. Do not narrate camera mood, atmosphere or generic tension as a substitute for plot. Do not write fragments, headlines, labels, unfinished clauses, empty transitions, repetitive hooks, or captions pretending to be narration.\n\nGOOD STYLE EXAMPLE (structure only; do not copy its facts): 'When the lawyer arrives, he tells the family that the police have reopened the case. This worries Daniel because he knows the investigation could expose the secret he has been hiding.' BAD STYLE EXAMPLE: 'A lawyer arrives, signaling a new layer of complexity. The urgency builds as danger looms.'\n\nEach scene must contain 2-3 complete, natural spoken sentences, usually 35-55 words. Each sentence must communicate a specific plot fact, action, decision, discovery, motive or consequence grounded in STORY BIBLE or TRANSCRIPT EVIDENCE. If evidence is unclear, say only what is known; never fill gaps with invented detail. Keep each part under 420 words. Keep all scenes in narration order and retain original story anchors unless a factual correction is necessary. Return all scenes, not a summary.\nSTORY BIBLE: "+json.dumps(story_bible,ensure_ascii=False)+"\nTRANSCRIPT EVIDENCE: "+json.dumps(evidence,ensure_ascii=False)+"\nCURRENT SCRIPT: "+json.dumps({"title":result.get("title","Movie Recap"),"segments":[{"part":x["part"],"narration":x.get("narration",""),"story_anchor":x["story_anchor"],"event":x.get("event","")} for x in valid]},ensure_ascii=False))
 edited=await ask(editor_prompt,"You are a demanding professional movie-recap script editor. Improve clarity without changing plot truth. Return only JSON.",schema_name="movie_recap_editor",schema=editor_schema,max_completion_tokens=8192)
 edited_valid=collect_valid(edited.get("segments",[]))
 if len(edited_valid)<15:
  raise RuntimeError(f"Story-editor revision returned only {len(edited_valid)} valid scenes. No video exported.")
 assign_balanced_parts(edited_valid)
 edited_words=episode_words(edited_valid)
 edited_counts={p:sum(1 for x in edited_valid if x["part"]==p) for p in (1,2,3)}
 if not all(0<edited_words[p]<=420 and edited_counts[p]>=5 for p in (1,2,3)) or sum(edited_words.values())<780:
  raise RuntimeError(f"Story-editor revision failed narration limits or coverage: words={edited_words}, scenes={edited_counts}. No video exported.")
 valid=edited_valid
 print("AHM_STORY_EDITOR_PASS_ACCEPTED","scenes",len(valid),"words",sum(edited_words.values()),"part_words",edited_words,flush=True)
 generic_patterns=("new layer of complexity","looming threats for the future","looming threats","things are about to change","little does he know","more than meets the eye","a twist of fate","the situation becomes more complicated","everything is about to change","a series of events","dark secrets begin to emerge","the stakes are higher than ever","what happens next will change everything","a shocking turn of events")
 for index,scene in enumerate(valid,1):
  narration=str(scene.get("narration","")).strip()
  sentence_count=len([part for part in re.split(r"(?<=[.!?])\s+",narration) if part.strip()])
  if len(narration.split())<22 or len(narration.split())>75 or narration[-1:] not in ".!?" or sentence_count<2:
   raise RuntimeError(f"Story quality gate: scene {index} is incomplete, fragmentary or outside the 22-75 word range. No video exported.")
  if any(phrase in narration.lower() for phrase in generic_patterns):
   raise RuntimeError(f"Story quality gate: scene {index} contains generic filler. No video exported.")
 # Keep the writer's story anchor until footage is independently verified.
 return {"title":result.get("title","Movie Recap"),"segments":valid}

async def align_scenes_to_visual_timeline(scenes,visual_timeline,duration):
 # Dedicated footage-director pass: match the completed script to visual evidence
 # across the full movie before the local frame-level verification pass.
 if not scenes or not visual_timeline:
  print("AHM_GLOBAL_VISUAL_ALIGNMENT_SKIPPED","missing scenes or visual evidence",flush=True)
  return scenes
 scene_evidence=[{"scene_index":i,"event":str(s.get("event",""))[:180],"narration":str(s.get("narration",""))[:360],"story_anchor":round(float(s.get("story_anchor",s.get("source_start",0))),1)} for i,s in enumerate(scenes)]
 visual_evidence=[{"visual_index":i,"timestamp":round(float(v.get("timestamp",0)),1),"description":str(v.get("visual",""))[:220]} for i,v in enumerate(visual_timeline[:360])]
 schema={"type":"object","properties":{"matches":{"type":"array","items":{"type":"object","properties":{"scene_index":{"type":"integer"},"visual_index":{"type":"integer"},"reason":{"type":"string"}},"required":["scene_index","visual_index","reason"],"additionalProperties":False}}},"required":["matches"],"additionalProperties":False}
 prompt=("You are the dedicated footage director for a finished movie recap script. Match EACH narration scene to the strongest directly supporting visual evidence from the entire original movie. "
 "The scene_index order is the FINAL narration order, not necessarily movie timestamp order: a true flash-forward hook may be followed by an earlier scene when the story rewinds. Do not reorder scenes. "
 "A match must visibly support the specific action, person, object or setting described, not merely share a mood or feature the same actor. "
 "Choose the exact visual timeline entry that best illustrates the narration. Reuse a visual entry only when that same shot/event genuinely supports more than one narration scene; do not force different footage just to avoid reuse. "
 "Do not invent visuals or timestamps. If no entry clearly supports a scene, set visual_index to -1 so its original transcript-grounded timestamp can be checked locally. "
 "Return one match for every scene, preserving scene_index values exactly.\nSCENES: "+json.dumps(scene_evidence,ensure_ascii=False)+
 "\nVISUAL TIMELINE: "+json.dumps(visual_evidence,ensure_ascii=False))
 try:
  result=await ask(prompt,"You are a visual continuity editor. Match narration only to directly supporting footage evidence. Never guess.",schema_name="global_visual_alignment",schema=schema,max_completion_tokens=min(4096,max(1200,len(scenes)*100)))
  by_scene={int(x.get("scene_index",-1)):x for x in result.get("matches",[]) if isinstance(x,dict)}
  aligned=0;unmatched=0
  for i,scene in enumerate(scenes):
   match=by_scene.get(i,{})
   try:vi=int(match.get("visual_index",-1))
   except (TypeError,ValueError):vi=-1
   if vi<0 or vi>=len(visual_evidence):
    scene["visual_alignment_status"]="unmatched"
    unmatched+=1
    continue
   item=visual_evidence[vi];start=float(item["timestamp"])
   if start<0 or start+8>duration:
    scene["visual_alignment_status"]="invalid_timestamp"
    unmatched+=1
    continue
   # Preserve the story anchor as a fallback only when no global visual match exists.
   # Narration order can intentionally differ from movie order for a hook.
   scene.setdefault("planned_source_start",float(scene.get("source_start",0)))
   scene["timeline_source_start"]=start
   scene["source_start"]=start
   scene["source_end"]=min(duration,start+18)
   scene["visual"]=item["description"]
   scene["visual_alignment_reason"]=str(match.get("reason",""))[:180]
   scene["visual_alignment_status"]="matched_to_timeline"
   aligned+=1
  print("AHM_GLOBAL_VISUAL_ALIGNMENT_COMPLETE","aligned",aligned,"unmatched",unmatched,"of",len(scenes),flush=True)
 except Exception as exc:
  print("AHM_GLOBAL_VISUAL_ALIGNMENT_FALLBACK",type(exc).__name__,str(exc)[:350],flush=True)
 return scenes


async def visually_match_scene(movie,scene,duration):
 # Verify each selected shot using three nearby original frames, not seven.
 key=os.getenv("GROQ_API_KEY","")
 base=float(scene.get("source_start",0))
 story_anchor=float(scene.get("planned_source_start",base))
 fallback=float(scene.get("timeline_source_start",story_anchor))
 if not key:
  scene["source_start"]=fallback;scene["source_end"]=min(duration,fallback+18)
  print("AHM_VISUAL_MATCH_SKIPPED_ROLLBACK",base,"to",fallback,"missing vision key",flush=True)
  return scene
 offsets=[-12,0,12]
 candidates=[]
 seen_times=set()
 for offset in offsets:
  t=round(max(0,min(duration-1,base+offset)),1)
  if t in seen_times:continue
  seen_times.add(t)
  frame=Path(tempfile.gettempdir())/f"ahm_frame_{uuid.uuid4().hex}.jpg"
  try:
   run(["ffmpeg","-y","-ss",str(t),"-i",str(movie),"-frames:v","1","-vf","scale=512:-1","-q:v","5",str(frame)])
   if frame.exists() and frame.stat().st_size>1000:
    import base64
    candidates.append((t,"data:image/jpeg;base64,"+base64.b64encode(frame.read_bytes()).decode("ascii")))
  except Exception as exc:
   print("AHM_FRAME_EXTRACTION_FAILED",type(exc).__name__,str(exc)[:160],flush=True)
  finally:
   frame.unlink(missing_ok=True)
 if len(candidates)<2:
  scene["source_start"]=fallback;scene["source_end"]=min(duration,fallback+18)
  print("AHM_VISUAL_MATCH_SKIPPED_ROLLBACK",base,"to",fallback,"insufficient candidate frames",flush=True)
  return scene
 model=os.getenv("VISUAL_MODEL","qwen/qwen3.8-27b").strip() or "qwen/qwen3.8-27b"
 content=[{"type":"text","text":"You are checking movie recap footage. Narration: "+str(scene.get("narration",""))+
  "\nChoose a candidate ONLY if it visibly supports the specific action, person, object or setting in the narration. Similar mood or the same actor is not enough. If none clearly supports it, return best=-1. Reply ONLY JSON with fields best (integer index, or -1) and reason. Candidate timestamps: "+
  ", ".join(f"{i}={t:.1f}s" for i,(t,_) in enumerate(candidates))}]
 for _,url in candidates:
  content.append({"type":"image_url","image_url":{"url":url}})
 payload={"model":model,"temperature":0,"max_completion_tokens":300,"messages":[{"role":"user","content":content}]}
 try:
  async with httpx.AsyncClient(timeout=90) as client:
   r=await client.post(os.getenv("LLM_BASE_URL","https://api.groq.com/openai/v1").rstrip("/")+"/chat/completions",
    headers={"Authorization":f"Bearer {key}"},json=payload)
  if r.status_code==429:
   retry=r.headers.get("retry-after")
   try:delay=max(5,min(90,float(retry))) if retry else 20
   except (ValueError,TypeError):delay=20
   print("AHM_VISUAL_MATCH_RATE_LIMIT","wait",int(delay),flush=True)
   await asyncio.sleep(delay)
   async with httpx.AsyncClient(timeout=90) as client:
    r=await client.post(os.getenv("LLM_BASE_URL","https://api.groq.com/openai/v1").rstrip("/")+"/chat/completions",
     headers={"Authorization":f"Bearer {key}"},json=payload)
  r.raise_for_status()
  raw=r.json()["choices"][0]["message"]["content"]
  match=re.search(r"\{.*\}",raw,re.S)
  decision=json.loads(match.group(0) if match else raw)
  index=int(decision.get("best",-1))
  if index<0 or index>=len(candidates):
   scene["source_start"]=fallback;scene["source_end"]=min(duration,fallback+18)
   print("AHM_VISUAL_MATCH_NO_CONFIDENT_FRAME_ROLLBACK",base,"to",fallback,str(decision.get("reason",""))[:180],flush=True)
   return scene
  chosen=candidates[index][0]
  scene["source_start"]=chosen;scene["source_end"]=min(duration,chosen+18)
  scene["visual_check"]=str(decision.get("reason",""))[:200]
  print("AHM_VISUAL_MATCH",chosen,scene.get("visual_check",""),flush=True)
 except Exception as exc:
  scene["source_start"]=fallback;scene["source_end"]=min(duration,fallback+18)
  print("AHM_VISUAL_MATCH_FALLBACK_ROLLBACK",base,"to",fallback,type(exc).__name__,str(exc)[:300],flush=True)
 await asyncio.sleep(2.5)
 return scene

def stamp(t):
 ms=max(0,int(t*1000));h=ms//3600000;ms%=3600000;m=ms//60000;ms%=60000;s=ms//1000;ms%=1000
 return f"{h:02}:{m:02}:{s:02},{ms:03}"
async def tts(text,voice,pace,path):
 # Prefer the requested Edge voice. If Edge repeatedly returns no audio, use
 # Google TTS as an explicit emergency fallback so a whole movie job is not lost.
 rate=f"{int((pace-1)*100):+d}%"
 requested=voice or "en-US-AndrewNeural"
 errors=[]
 for attempt in range(3):
  try:
   if path.exists():path.unlink()
   import edge_tts
   await edge_tts.Communicate(text,voice=requested,rate=rate).save(str(path))
   if path.exists() and path.stat().st_size>1024:
    print("AHM_TTS_SUCCESS",requested,"attempt",attempt+1,flush=True)
    return
   raise RuntimeError("Edge TTS returned an empty or incomplete audio file.")
  except Exception as exc:
   errors.append(f"{requested} attempt {attempt+1}: {type(exc).__name__}: {str(exc)[:240]}")
   print("AHM_TTS_RETRY",requested,attempt+1,type(exc).__name__,str(exc)[:300],flush=True)
   if path.exists():path.unlink()
   if attempt<2:await asyncio.sleep(2*(attempt+1))
 # Second fallback: Google TTS. Third fallback: offline espeak-ng installed in worker image.
 lang="sw" if (requested.startswith("sw-") or "Kiswahili" in str(voice)) else "en"
 try:
  from gtts import gTTS
  if path.exists():path.unlink()
  await asyncio.to_thread(gTTS(text=text,lang=lang,slow=(pace<0.95)).save,str(path))
  if path.exists() and path.stat().st_size>1024:
   print("AHM_TTS_FALLBACK_GOOGLE",lang,"requested_voice",requested,flush=True)
   return
  raise RuntimeError("Google TTS returned an empty audio file.")
 except Exception as fallback_exc:
  errors.append(f"Google fallback: {type(fallback_exc).__name__}: {str(fallback_exc)[:240]}")
  print("AHM_TTS_GOOGLE_FAILED",type(fallback_exc).__name__,str(fallback_exc)[:240],flush=True)
  if path.exists():path.unlink()
 try:
  speed=max(100,min(220,int(155*float(pace))))
  local_voice="sw" if lang=="sw" else "en-us"
  await asyncio.to_thread(subprocess.run,["espeak-ng","-v",local_voice,"-s",str(speed),"-w",str(path),text],check=True,stdout=subprocess.DEVNULL,stderr=subprocess.PIPE)
  if path.exists() and path.stat().st_size>1024:
   print("AHM_TTS_FALLBACK_OFFLINE",local_voice,"requested_voice",requested,flush=True)
   return
  raise RuntimeError("Offline espeak-ng returned an empty audio file.")
 except Exception as offline_exc:
  errors.append(f"Offline fallback: {type(offline_exc).__name__}: {str(offline_exc)[:240]}")
  if path.exists():path.unlink()
 raise RuntimeError("Narration failed with Edge, Google and offline TTS. "+" | ".join(errors[-5:]))
def subtitles(audio,text,path):
 words=[]
 try:
  rows,_=transcribe(audio,True)
  words=[w for seg in rows for w in seg.get("words",[])]
 except Exception as exc:
  print("AHM_SUBTITLE_WORD_TIMING_FALLBACK",type(exc).__name__,str(exc)[:300],flush=True)
 if not words:
  tokens=text.split()
  dur=float(run(["ffprobe","-v","error","-show_entries","format=duration","-of","default=noprint_wrappers=1:nokey=1",str(audio)]).strip())
  words=[{"word":w,"start":i*dur/max(1,len(tokens)),"end":(i+1)*dur/max(1,len(tokens))} for i,w in enumerate(tokens)]
 def ass_time(seconds):
  cs=max(0,int(round(float(seconds)*100)))
  return f"{cs//360000:01}:{(cs//6000)%60:02}:{(cs//100)%60:02}.{cs%100:02}"
 header="""[Script Info]
ScriptType: v4.00+
PlayResX: 1080
PlayResY: 1440
WrapStyle: 2
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Default,DejaVu Sans,36,&H00FFFFFF,&H00FFFFFF,&H00101010,&H99000000,-1,0,0,0,100,100,0,0,1,4,2,2,100,100,185,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
 lines=[]
 # Large, high-contrast bottom-centered captions in short natural phrases. Keep the lower safe-zone clear of app controls.
 i=0
 while i<len(words):
  group=[]
  while i<len(words) and len(group)<4:
   group.append(words[i]);i+=1
   token=str(group[-1]["word"]).strip()
   if len(group)>=4 and token.endswith((".", "!", "?", ",", ";", ":")):break
  start=max(0.0,float(group[0]["start"])-0.12);end=max(start+0.18,float(group[-1]["end"])-0.08)
  caption=" ".join(str(w["word"]).replace("{","(").replace("}",")").strip() for w in group).upper()
  lines.append(f"Dialogue: 0,{ass_time(start)},{ass_time(end)},Default,,0,0,0,,{{\\an2\\bord3\\shad1}}"+caption)
 path.write_text(header+"\n".join(lines)+"\n",encoding="utf-8")
def render(movie,audio,srt,start,end,out,has_source_audio=True):
 clip_duration=max(1.0,end-start)
 vf="scale=1080:1440:force_original_aspect_ratio=increase,crop=1080:1440,fps=30,tpad=stop_mode=clone:stop_duration=90,subtitles="+str(srt).replace(":","\\:")
 cmd=["ffmpeg","-y","-ss",str(start),"-t",str(clip_duration),"-i",str(movie),"-i",str(audio),"-vf",vf]
 if has_source_audio:
  mix="[0:a:0]volume=0.12,aresample=48000[film];[1:a:0]volume=1.0,aresample=48000[voice];[voice][film]amix=inputs=2:duration=first:dropout_transition=1,loudnorm=I=-16:TP=-1.5[aout]"
  cmd += ["-filter_complex",mix,"-map","0:v:0","-map","[aout]"]
 else:
  cmd += ["-map","0:v:0","-map","1:a:0"]
 cmd += ["-c:v","libx264","-preset",os.getenv("FFMPEG_PRESET","veryfast"),"-crf","22","-pix_fmt","yuv420p","-r","30","-c:a","aac","-b:a","192k","-shortest","-movflags","+faststart",str(out)]
 run(cmd)

def choose_music_track(scenes):
 text_value=" ".join(str(scene.get("event",""))+" "+str(scene.get("narration","")) for scene in scenes).lower()
 moods=[
  (("fight","battle","attack","chase","escape","weapon","explosion","race","revenge"),"overdrive-signal-lost.mp3"),
  (("death","danger","murder","secret","mystery","fear","dark","threat","betray","disappear"),"ash.mp3"),
  (("hope","victory","save","rescue","love","reunite","freedom","success","together"),"horizon-monolith.mp3"),
  (("memory","past","childhood","remember","family","goodbye","loss","sad","letter"),"old-photos-outlands.mp3"),
  (("quiet","peace","calm","journey","travel","discover","beautiful"),"afterglow-vast.mp3"),
 ]
 for words,track in moods:
  if any(word in text_value for word in words):return track
 return "beneath.mp3"
def download_music(track,directory):
 directory.mkdir(parents=True,exist_ok=True)
 path=directory/track
 if path.exists() and path.stat().st_size>10000:return path
 url="https://raw.githubusercontent.com/farmmer938-lgtm/aeris-cc0-music/main/tracks/"+track
 response=requests.get(url,timeout=(15,60))
 response.raise_for_status()
 if len(response.content)<10000:raise RuntimeError("Free background music download was incomplete.")
 path.write_bytes(response.content)
 return path
def download_url(s3,key):
 filename=Path(key).name.replace('"', "")
 return s3.generate_presigned_url("get_object",Params={"Bucket":os.environ["R2_BUCKET"],"Key":key,"ResponseContentType":"application/octet-stream","ResponseContentDisposition":f'attachment; filename="{filename}"'},ExpiresIn=604800)
async def process(job_id,payload):
 tmp=Path(tempfile.mkdtemp(prefix="ahm-recap-"))
 try:
  s3=store();settings=payload.get("settings",{});movie=tmp/"movie.mp4"
  segment_keys=payload.get("segment_keys") or []
  if segment_keys:
   if not isinstance(segment_keys,list) or not 2<=len(segment_keys)<=24 or any(not isinstance(k,str) or not k.startswith("incoming/") for k in segment_keys):
    raise RuntimeError("Invalid segmented movie upload: expected 2–24 ordered incoming sections.")
   update(job_id,status="running",stage=f"Downloading movie sections · 0/{len(segment_keys)}",progress=2)
   segment_paths=[]
   for idx,key in enumerate(segment_keys):
    seg=tmp/f"segment_{idx:03}.mp4"
    s3.download_file(os.environ["R2_BUCKET"],key,str(seg));segment_paths.append(seg)
    update(job_id,stage=f"Downloading movie sections · {idx+1}/{len(segment_keys)}",progress=2+int((idx+1)/len(segment_keys)*5))
   concat_file=tmp/"segments.txt"
   concat_file.write_text(chr(10).join("file '"+str(p)+"'" for p in segment_paths)+chr(10),encoding="utf-8")
   update(job_id,stage="Joining split sections into the full movie",progress=8)
   try:
    run(["ffmpeg","-y","-f","concat","-safe","0","-i",str(concat_file),"-c","copy","-movflags","+faststart",str(movie)])
   except Exception:
    movie.unlink(missing_ok=True)
    run(["ffmpeg","-y","-f","concat","-safe","0","-i",str(concat_file),"-c:v","libx264","-preset","veryfast","-crf","23","-c:a","aac","-movflags","+faststart",str(movie)])
   update(job_id,stage="Full movie reassembled · checking duration",progress=10)
  else:
   update(job_id,status="running",stage="Downloading original movie",progress=2)
   s3.download_file(os.environ["R2_BUCKET"],payload["object_key"],str(movie))
  probe=json.loads(run(["ffprobe","-v","error","-show_entries","format=duration:stream=codec_type","-of","json",str(movie)]));duration=float(probe["format"]["duration"])
  has_source_audio=any(stream.get("codec_type")=="audio" for stream in probe.get("streams",[]))
  if duration<60:raise RuntimeError("The uploaded file is too short to be a full movie.")
  if duration>14400:raise RuntimeError("The current maximum movie length is four hours.")
  audio=tmp/"full_audio.wav";update(job_id,stage="Extracting complete movie audio",progress=7)
  run(["ffmpeg","-y","-i",str(movie),"-vn","-ac","1","-ar","16000","-c:a","pcm_s16le",str(audio)])
  update(job_id,stage="Transcribing the entire movie",progress=12)
  transcript,detected=await transcribe_movie(audio,duration,job_id)
  if len(transcript)<5:raise RuntimeError("Not enough dialogue was detected to analyse the movie.")
  update(job_id,stage="Analysing characters, twists and the ending",progress=36,transcript_segments=len(transcript),detected_language=detected)
  update(job_id,stage="Building visual story timeline from the whole movie",progress=37)
  visual_timeline=await build_visual_timeline(movie,duration)
  update(job_id,stage="Writing the full recap · story director",progress=39)
  recap=await plan_recap(transcript,duration,settings,visual_timeline)
  update(job_id,stage="Story complete · footage director assigning original shots",progress=40)
  recap["segments"]=await align_scenes_to_visual_timeline(recap["segments"],visual_timeline,duration)
  update(job_id,stage="Checking narration against original movie frames",progress=42)
  # Verify every chosen shot against sampled frames near its timestamp. Model errors safely fall back.
  total_visual_scenes=len(recap["segments"])
  for index,scene in enumerate(recap["segments"]):
   await visually_match_scene(movie,scene,duration)
   update(job_id,stage=f"Visual matching · scene {index+1}/{total_visual_scenes}",progress=42+int((index+1)/total_visual_scenes*3))
  # Never export a recap that merely looks "complete" while its footage mapping failed.
  # At least 10 whole-movie visual samples and direct support for 65% of narration scenes are required.
  supported_scenes=sum(1 for scene in recap["segments"] if scene.get("visual_alignment_status")=="matched_to_timeline" or scene.get("visual_check"))
  minimum_supported=max(3,int(total_visual_scenes*0.65+0.999))
  if len(visual_timeline or [])<10 or supported_scenes<minimum_supported:
   raise RuntimeError(f"Visual quality gate failed: {len(visual_timeline or [])} timeline samples and {supported_scenes}/{total_visual_scenes} supported scenes; need at least 10 samples and {minimum_supported} supported scenes. No recap videos were exported.")
  (tmp/"recap_script.json").write_text(json.dumps(recap,ensure_ascii=False,indent=2),encoding="utf-8")
  clips={1:[],2:[],3:[]};clip_durations={1:[],2:[],3:[]};durations={1:0,2:0,3:0};voice_durations={1:0.0,2:0.0,3:0.0};total=len(recap["segments"])
  for i,scene in enumerate(recap["segments"]):
   narration=str(scene.get("narration","")).strip()
   if not narration:continue
   voice=settings.get("voice","en-US-AndrewNeural")
   if settings.get("language")=="Kiswahili" and not voice.startswith("sw-"):voice="sw-KE-RafikiNeural"
   audio_file=tmp/f"voice_{i:03}.mp3";srt=tmp/f"subs_{i:03}.ass";clip=tmp/f"clip_{i:03}.mp4"
   await tts(narration,voice,float(settings.get("pace",1)),audio_file)
   subtitles(audio_file,narration,srt)
   voice_seconds=float(run(["ffprobe","-v","error","-show_entries","format=duration","-of","default=noprint_wrappers=1:nokey=1",str(audio_file)]).strip())
   part=int(scene["part"]);voice_durations[part]+=voice_seconds
   if voice_durations[part]>180:raise RuntimeError(f"Episode {part} narration exceeds 3 minutes ({voice_durations[part]:.1f}s); refusing export.")
   clip_start=float(scene["source_start"]);clip_end=float(scene["source_end"])
   needed=voice_seconds+0.25
   if clip_end-clip_start<needed:
    clip_end=min(duration,clip_start+needed)
    if clip_end-clip_start<needed:clip_start=max(0,clip_end-needed)
   render(movie,audio_file,srt,clip_start,clip_end,clip,False)
   clips[part].append(clip)
   clip_seconds=float(run(["ffprobe","-v","error","-show_entries","format=duration","-of","default=noprint_wrappers=1:nokey=1",str(clip)]).strip())
   clip_durations[part].append(clip_seconds)
   durations[part]+=clip_seconds
   update(job_id,stage=f"Editing original footage · scene {i+1}/{total}",progress=45+int((i+1)/total*48))
  episodes=[]
  for part in (1,2,3):
   if not clips[part]:raise RuntimeError(f"Episode {part} has no footage.")
   out=tmp/f"AHM_Movies_Part_{part}.mp4"
   # Blend picture cuts with a short cinematic dissolve. Keep narration in a
   # straight chronological audio concat so words never overlap across scenes.
   fade=min(0.25,max(0.15,min(clip_durations[part])/8))
   inputs=[]
   filters=[]
   for index,clip_path in enumerate(clips[part]):
    inputs += ["-i",str(clip_path)]
    filters.append(f"[{index}:v:0]format=yuv420p[v{index}]")
    filters.append(f"[{index}:a:0]aresample=48000,aformat=channel_layouts=stereo,asetpts=PTS-STARTPTS[a{index}]")
   if len(clips[part])==1:
    filters += ["[v0]null[vout]","[a0]anull[aout]"]
   else:
    previous="v0"
    elapsed=clip_durations[part][0]
    for index in range(1,len(clips[part])):
     output=f"vx{index}"
     offset=max(0.0,elapsed-fade*index)
     filters.append(f"[{previous}][v{index}]xfade=transition=fade:duration={fade:.3f}:offset={offset:.3f}[{output}]")
     previous=output
     elapsed+=clip_durations[part][index]
    filters.append(f"[{previous}]null[vout]")
    audio_previous="a0"
    for index in range(1,len(clips[part])):
     audio_output=f"ax{index}"
     filters.append(f"[{audio_previous}][a{index}]acrossfade=d={fade:.3f}:c1=tri:c2=tri[{audio_output}]")
     audio_previous=audio_output
    filters.append(f"[{audio_previous}]anull[aout]")
   # Add a quiet, automatically selected CC0 instrumental bed. The source film
   # soundtrack remains muted; only narration and licensed background music are exported.
   part_scenes=[scene for scene in recap["segments"] if int(scene.get("part",1))==part]
   music_track=choose_music_track(part_scenes)
   music_path=None
   try:
    music_path=download_music(music_track,tmp/"music")
    music_duration=max(1.0,sum(clip_durations[part])-fade*(len(clip_durations[part])-1))
    music_index=len(clips[part])
    inputs += ["-stream_loop","-1","-i",str(music_path)]
    fade_out=max(0.0,music_duration-2.0)
    filters.append(f"[{music_index}:a:0]aresample=48000,volume=0.40,atrim=0:{music_duration:.3f},afade=t=in:st=0:d=1,afade=t=out:st={fade_out:.3f}:d={min(2.0,music_duration):.3f}[music]")
    filters.append("[aout][music]amix=inputs=2:duration=first:dropout_transition=1:normalize=0,alimiter=limit=0.95[finalaudio]")
    audio_map="[finalaudio]"
    print("AHM_FREE_BACKGROUND_MUSIC",part,music_track,flush=True)
   except Exception as music_error:
    audio_map="[aout]"
    print("AHM_FREE_BACKGROUND_MUSIC_UNAVAILABLE",part,type(music_error).__name__,str(music_error)[:300],flush=True)
   run(["ffmpeg","-y",*inputs,"-filter_complex",";".join(filters),"-map","[vout]","-map",audio_map,"-c:v","libx264","-preset",os.getenv("FFMPEG_PRESET","veryfast"),"-crf","21","-pix_fmt","yuv420p","-r","30","-c:a","aac","-b:a","192k","-ar","48000","-movflags","+faststart",str(out)])
   key=f"exports/{job_id}/AHM_Movies_Part_{part}.mp4"
   qc=json.loads(run(["ffprobe","-v","error","-show_entries","format=duration:stream=codec_type,width,height","-of","json",str(out)]))
   video_stream=next((x for x in qc.get("streams",[]) if x.get("codec_type")=="video"),None)
   audio_stream=next((x for x in qc.get("streams",[]) if x.get("codec_type")=="audio"),None)
   if not video_stream or not audio_stream or video_stream.get("width")!=1080 or video_stream.get("height")!=1440:
    raise RuntimeError(f"Part {part} failed final video/audio/resolution quality checks.")
   seconds=int(float(qc["format"]["duration"]))
   if seconds<1:raise RuntimeError(f"Part {part} contains no usable duration.")
   if seconds>180:raise RuntimeError(f"Part {part} exceeds 3 minutes ({seconds}s); refusing to export.")
   s3.upload_file(str(out),os.environ["R2_BUCKET"],key,ExtraArgs={"ContentType":"video/mp4"})
   episodes.append({"title":f"Part {part}","part":part,"duration":f"{seconds//60}:{seconds%60:02}","download_url":download_url(s3,key)})
  visual_counts={
   "scenes":len(recap.get("segments",[])),
   "timeline_matches":sum(1 for x in recap.get("segments",[]) if x.get("visual_alignment_status")=="matched_to_timeline"),
   "locally_verified":sum(1 for x in recap.get("segments",[]) if x.get("visual_check")),
   "unmatched":sum(1 for x in recap.get("segments",[]) if x.get("visual_alignment_status")=="unmatched"),
   "timeline_entries":len(visual_timeline or []),
   "narration_words":sum(len(str(x.get("narration","")).split()) for x in recap.get("segments",[])),
   "part_scene_counts":{str(p):sum(1 for x in recap.get("segments",[]) if int(x.get("part",1))==p) for p in (1,2,3)}
  }
  update(job_id,status="completed",stage="Three recap episodes ready",progress=100,episodes=episodes,recap_script=recap,visual_timeline=visual_timeline[:360],visual_diagnostics=visual_counts)
 except Exception as exc:
  print("AHM_JOB_PROCESSING_FAILED",job_id,type(exc).__name__,str(exc)[:1200],flush=True)
  traceback.print_exc()
  try:
   update(job_id,status="failed",stage="Processing failed",error=f"{type(exc).__name__}: {str(exc)}"[:1200])
  except Exception as state_exc:
   print("AHM_JOB_FAILURE_STATE_SAVE_FAILED",job_id,type(state_exc).__name__,str(state_exc)[:1200],flush=True)
   traceback.print_exc()
 finally:
  shutil.rmtree(tmp,ignore_errors=True)
@app.get("/", include_in_schema=False)
@app.get("/health")
def health():
 return {"ok":True,"service":"ahm-movies-worker","storage_configured":all(os.getenv(x) for x in ["R2_ACCOUNT_ID","R2_ACCESS_KEY_ID","R2_SECRET_ACCESS_KEY","R2_BUCKET"]),"llm_configured":bool(os.getenv("GROQ_API_KEY"))}
@app.post("/jobs")
async def create(payload:dict,x_ahm_worker_token:str|None=Header(default=None)):
 auth(x_ahm_worker_token)
 segment_keys=payload.get("segment_keys") or []
 valid_segments=isinstance(segment_keys,list) and 2<=len(segment_keys)<=24 and all(isinstance(k,str) and k.startswith("incoming/") and ".." not in k for k in segment_keys)
 valid_single=isinstance(payload.get("object_key"),str) and payload["object_key"].startswith("incoming/") and ".." not in payload["object_key"]
 if not valid_segments and not valid_single:raise HTTPException(400,"Invalid movie object key or segmented upload keys.")
 jid=uuid.uuid4().hex
 job={"id":jid,"status":"queued","stage":"Waiting for worker","progress":0,"created_at":time.time(),"payload":payload}
 with LOCK:JOBS[jid]=job
 try:
  save_job(jid,job)
 except Exception as exc:
  print("AHM_JOB_CREATE_R2_FAILURE",jid,type(exc).__name__,str(exc)[:1200],flush=True)
  raise HTTPException(503,f"Job could not be saved to persistent storage: {type(exc).__name__}: {str(exc)[:500]}")
 dispatcher=getattr(app.state,"dispatch_job",None)
 if dispatcher is not None:
  try:dispatcher(jid,payload)
  except Exception as exc:
   print("AHM_JOB_DISPATCH_FAILURE",jid,type(exc).__name__,str(exc)[:1500],flush=True)
   try:
    update(jid,status="failed",stage="Could not queue processing job",error=type(exc).__name__+": "+str(exc)[:800])
   except Exception as persist_exc:
    print("AHM_JOB_FAILURE_STATUS_WRITE_ERROR",jid,type(persist_exc).__name__,str(persist_exc)[:600],flush=True)
   raise HTTPException(503,"Job dispatch failed: "+type(exc).__name__+": "+str(exc)[:500])
 else:
  # Local-development fallback only. Modal deployments always use a separate durable function.
  asyncio.create_task(process(jid,payload))
 return {"id":jid,"status":"queued","stage":"Waiting for worker","progress":0}

@app.post("/jobs/{job_id}/retry")
def retry_job(job_id:str,payload:dict|None=None,x_ahm_worker_token:str|None=Header(default=None)):
 auth(x_ahm_worker_token)
 job=load_job(job_id,refresh=True)
 if not job:raise HTTPException(404,"Job not found.")
 payload=job.get("payload") or payload
 if not isinstance(payload,dict):raise HTTPException(409,"Upload recovery data is missing. Cannot restart without movie object keys.")
 update(job_id,payload=payload)
 if job.get("status")=="completed":return {"id":job_id,"status":"completed","stage":job.get("stage","Completed"),"progress":job.get("progress",100)}
 update(job_id,status="queued",stage="Restart requested · waiting for worker",progress=0,error=None)
 dispatcher=getattr(app.state,"dispatch_job",None)
 if dispatcher is None:raise HTTPException(503,"Worker dispatcher is unavailable.")
 try:dispatcher(job_id,payload)
 except Exception as exc:
  update(job_id,status="failed",stage="Worker restart dispatch failed",error=f"{type(exc).__name__}: {str(exc)[:700]}")
  raise HTTPException(503,"Could not restart worker: "+str(exc)[:500])
 return {"id":job_id,"status":"queued","stage":"Restart requested · waiting for worker","progress":0}

@app.get("/jobs/{job_id}")
def get_job(job_id:str,x_ahm_worker_token:str|None=Header(default=None)):
 auth(x_ahm_worker_token)
 job=load_job(job_id,refresh=True)
 if not job:raise HTTPException(404,"Job not found.")
 return job


def write_diagnostic_state(job_id,state):
 body=json.dumps(state,ensure_ascii=False).encode("utf-8")
 store().put_object(Bucket=os.environ["R2_BUCKET"],Key=f"diagnostics/{job_id}/status.json",Body=body,ContentType="application/json")

def build_contact_sheet(job_id):
 tmp=Path(tempfile.mkdtemp(prefix="ahm-diagnostic-"))
 try:
  job=load_job(job_id,refresh=True)
  if not job:raise RuntimeError("Stored movie job was not found.")
  payload=job.get("payload") or {}
  segment_keys=payload.get("segment_keys") or []
  object_key=payload.get("object_key")
  if segment_keys:
   if not isinstance(segment_keys,list) or not 2<=len(segment_keys)<=24 or any(not isinstance(k,str) or not k.startswith("incoming/") or ".." in k for k in segment_keys):
    raise RuntimeError("Stored movie section keys are invalid.")
  elif not isinstance(object_key,str) or not object_key.startswith("incoming/") or ".." in object_key:
   raise RuntimeError("This job does not contain a valid original movie key.")
  client=store()
  write_diagnostic_state(job_id,{"status":"running","job_id":job_id})
  movie=tmp/"source.mp4"
  if segment_keys:
   segment_paths=[]
   for index,key in enumerate(segment_keys):
    path=tmp/f"section_{index:03}.mp4"
    client.download_file(os.environ["R2_BUCKET"],key,str(path))
    segment_paths.append(path)
   concat=tmp/"sections.txt"
   concat.write_text("\n".join("file '"+str(p)+"'" for p in segment_paths)+"\n",encoding="utf-8")
   try:
    run(["ffmpeg","-y","-f","concat","-safe","0","-i",str(concat),"-c","copy","-movflags","+faststart",str(movie)])
   except Exception:
    movie.unlink(missing_ok=True)
    run(["ffmpeg","-y","-f","concat","-safe","0","-i",str(concat),"-c:v","libx264","-preset","ultrafast","-crf","25","-c:a","aac",str(movie)])
  else:
   client.download_file(os.environ["R2_BUCKET"],object_key,str(movie))
  probe=json.loads(run(["ffprobe","-v","error","-show_entries","format=duration","-of","json",str(movie)]))
  duration=float(probe["format"]["duration"])
  if not 60<=duration<=14400:raise RuntimeError("Original movie duration is outside the supported 1–240 minute range.")
  frame_count=48
  interval=duration/frame_count
  frames=tmp/"frame_%03d.jpg"
  run(["ffmpeg","-y","-i",str(movie),"-vf",f"fps=1/{interval:.6f},scale=320:-1","-frames:v",str(frame_count),"-q:v","5",str(frames)])
  extracted=sorted(tmp.glob("frame_*.jpg"))
  if len(extracted)<12:raise RuntimeError(f"Only {len(extracted)} diagnostic frames could be extracted.")
  sheet=tmp/"contact_sheet.jpg"
  run(["ffmpeg","-y","-framerate","1","-i",str(frames),"-vf","tile=6x8:padding=8:margin=8:color=black","-frames:v","1","-q:v","4",str(sheet)])
  key=f"diagnostics/{job_id}/full-movie-contact-sheet.jpg"
  client.upload_file(str(sheet),os.environ["R2_BUCKET"],key,ExtraArgs={"ContentType":"image/jpeg"})
  state={"status":"completed","job_id":job_id,"duration_seconds":round(duration,1),"frames_sampled":len(extracted),"frame_interval_seconds":round(interval,2),"samples":[{"index":i,"timestamp_seconds":round(i*interval,1)} for i in range(len(extracted))],"contact_sheet_key":key}
  write_diagnostic_state(job_id,state)
  print("AHM_DIAGNOSTIC_CONTACT_SHEET_READY",job_id,"duration",round(duration,1),"frames",len(extracted),"key",key,flush=True)
  return state
 except Exception as exc:
  print("AHM_DIAGNOSTIC_CONTACT_SHEET_FAILED",job_id,type(exc).__name__,str(exc)[:800],flush=True)
  try:write_diagnostic_state(job_id,{"status":"failed","job_id":job_id,"error":f"{type(exc).__name__}: {str(exc)[:400]}"})
  except Exception as save_exc:print("AHM_DIAGNOSTIC_STATE_SAVE_FAILED",job_id,type(save_exc).__name__,str(save_exc)[:300],flush=True)
  raise
 finally:
  shutil.rmtree(tmp,ignore_errors=True)

@app.post("/diagnostics/{job_id}/contact-sheet")
def start_contact_sheet(job_id:str,x_ahm_worker_token:str|None=Header(default=None)):
 auth(x_ahm_worker_token)
 if not re.fullmatch(r"[a-fA-F0-9]{32}",job_id):raise HTTPException(400,"Invalid diagnostic job ID.")
 job=load_job(job_id,refresh=True)
 if not job:raise HTTPException(404,"Job not found.")
 try:
  obj=store().get_object(Bucket=os.environ["R2_BUCKET"],Key=f"diagnostics/{job_id}/status.json")
  state=json.loads(obj["Body"].read().decode("utf-8"))
 except Exception:state={}
 if state.get("status") in ("queued","running","completed"):return {"ok":True,**state}
 write_diagnostic_state(job_id,{"status":"queued","job_id":job_id})
 dispatcher=getattr(app.state,"dispatch_diagnostic",None)
 if dispatcher is None:raise HTTPException(503,"Diagnostic worker dispatcher is unavailable.")
 try:dispatcher(job_id)
 except Exception as exc:
  write_diagnostic_state(job_id,{"status":"failed","job_id":job_id,"error":f"{type(exc).__name__}: {str(exc)[:300]}"})
  raise HTTPException(503,"Could not queue movie inspection: "+str(exc)[:300])
 return {"ok":True,"status":"queued","job_id":job_id}

@app.get("/diagnostics/{job_id}/contact-sheet")
def get_contact_sheet(job_id:str,x_ahm_worker_token:str|None=Header(default=None)):
 auth(x_ahm_worker_token)
 if not re.fullmatch(r"[a-fA-F0-9]{32}",job_id):raise HTTPException(400,"Invalid diagnostic job ID.")
 try:
  obj=store().get_object(Bucket=os.environ["R2_BUCKET"],Key=f"diagnostics/{job_id}/status.json")
  state=json.loads(obj["Body"].read().decode("utf-8"))
 except Exception:raise HTTPException(404,"Movie inspection has not been requested yet.")
 if state.get("status")=="completed" and state.get("contact_sheet_key"):
  state["download_url"]=store().generate_presigned_url("get_object",Params={"Bucket":os.environ["R2_BUCKET"],"Key":state["contact_sheet_key"],"ResponseContentType":"image/jpeg"},ExpiresIn=3600)
  state["expires_in_seconds"]=3600
 return {"ok":True,**state}

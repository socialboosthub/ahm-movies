(() => {
"use strict";
const $=id=>document.getElementById(id);
const state={file:null,objectKey:null,jobId:null,uploading:false,polling:false,previewUrl:null,uploadTestFailed:false,multipartSession:null,segments:[],recapBaseName:"AHM_Movies",downloadBatchId:""};
const allowed=new Set(["video/mp4","video/quicktime","video/x-matroska","video/webm","video/mpeg"]);
const bytes=n=>n<1024**3?(n/1024**2).toFixed(1)+" MB":(n/1024**3).toFixed(2)+" GB";
function randomBatchCode(){const chars="ABCDEFGHJKLMNPQRSTUVWXYZ23456789";let code="";for(let i=0;i<4;i++)code+=chars[Math.floor(Math.random()*chars.length)];return code;}
function status(message,type=""){$("jobStatus").textContent=message;$("jobStatus").className="job-status "+type;}
function recoveryButton(label,fn){const b=document.createElement("button");b.type="button";b.className="secondary-btn";b.textContent=label;b.style.marginTop="10px";b.onclick=fn;$("jobStatus").appendChild(b);}
async function restartWorker(){if(!state.jobId)return;status("Requesting worker restart…","working");try{let recovery={};try{recovery=JSON.parse(localStorage.getItem("ahm_movies_recovery_payload_"+state.jobId)||"{}");}catch{}const d=await api("/api/recap/jobs/"+encodeURIComponent(state.jobId)+"/retry",{method:"POST",headers:{"content-type":"application/json"},body:JSON.stringify(recovery)});state.polling=true;status(d.stage||"Worker restarted · checking progress","working");await poll();}catch(e){status("Worker restart failed: "+e.message,"error");recoveryButton("Retry worker again",restartWorker);}}
function setConnection(label,ok){$("connection").textContent=label;$("connection").className="status-pill "+(ok?"online":"offline");}
async function api(url,options={}){const r=await fetch(url,options);const d=await r.json().catch(()=>({}));if(!r.ok)throw new Error(d.error||"Request failed ("+r.status+")");return d;}
async function browserUploadCheck(){
 const sizes=[32*1024,1024*1024,5*1024*1024];
 for(const size of sizes){
  const label=size===32*1024?"32 KB":size===1024*1024?"1 MB":"5 MB";
  const filename="ahm-connection-test-"+size+".mp4";
  const created=await api("/api/recap/multipart/create",{method:"POST",headers:{"content-type":"application/json"},body:JSON.stringify({filename,contentType:"video/mp4",size})});
  const blob=new Blob([new Uint8Array(size)],{type:"video/mp4"});
  try{
   const signed=await api("/api/recap/multipart/part-url",{method:"POST",headers:{"content-type":"application/json"},body:JSON.stringify({objectKey:created.objectKey,uploadId:created.uploadId,partNumber:1})});
   const xhr=await xhrPut(signed.uploadUrl,new Blob([new Uint8Array(size)]),null,null,180000);
   const etag=xhr.getResponseHeader("ETag");
   if(!etag)throw new Error(label+" test: ETag not exposed.");
   await api("/api/recap/multipart/complete",{method:"POST",headers:{"content-type":"application/json"},body:JSON.stringify({objectKey:created.objectKey,uploadId:created.uploadId,parts:[{PartNumber:1,ETag:etag,Size:blob.size}]})});
   await api("/api/recap/multipart/test-cleanup",{method:"POST",headers:{"content-type":"application/json"},body:JSON.stringify({objectKey:created.objectKey})});
  }catch(e){
   await api("/api/recap/multipart/abort",{method:"POST",headers:{"content-type":"application/json"},body:JSON.stringify({objectKey:created.objectKey,uploadId:created.uploadId})}).catch(()=>{});
   throw new Error(label+" multipart upload failed: "+e.message);
  }
 }
}
async function checkHealth(){
 try{
  const h=await api("/api/recap/health");
  const storage=h.storage==="ready",worker=h.worker==="connected";
  setConnection(storage&&worker?"Services connected":"Setup required",storage&&worker);
  $("serviceNote").textContent=storage&&worker?"Storage and the movie-processing worker are connected. You can start a real recap job.":"Backend routes are installed, but production services are not configured yet. Storage: "+h.storage+". Processing worker: "+h.worker+".";
  if(!storage||!worker){$("startBtn").disabled=true;status("Backend is online. Complete the storage and worker setup before processing a full movie.","warning");}
  else {
   $("startBtn").disabled=true;
   // Do not run a tiny diagnostic PUT from the mobile browser on page load.
   // Android browsers/network filters can block that test (XHR status 0) even
   // though the signed multipart upload flow may still work. Let the real upload
   // attempt determine connectivity and use its retry/reporting logic.
   state.uploadTestFailed=false;
   $("serviceNote").textContent="Storage and processing worker are connected. Browser upload will be verified during the real upload.";
   updateStart();
  }
 }catch(e){setConnection("API unavailable",false);$("serviceNote").textContent=e.message;$("startBtn").disabled=true;}
}
function updateStart(){$("startBtn").disabled=!state.file||state.uploading||state.polling;if(state.uploadTestFailed&&!state.uploading&&!state.polling){$("startBtn").textContent="Try upload anyway →";}}
function selectFile(file){
 if(!file)return;
 if(!allowed.has(file.type)){status("Unsupported file type. Choose MP4, MOV, MKV, WebM or MPEG.","error");return;}
 if(file.size>4.5*1024**3){status("This file is over the current 4.5 GB upload limit.","error");return;}
 state.file=file;$("fileTitle").textContent=file.name;$("fileMeta").textContent=bytes(file.size)+" · "+file.type;
 if(state.previewUrl)URL.revokeObjectURL(state.previewUrl);
 state.previewUrl=URL.createObjectURL(file);const preview=$("moviePreview");preview.src=state.previewUrl;preview.preload="metadata";preview.hidden=false;preview.load();preview.onerror=()=>{status("Movie selected, but this browser cannot preview its video codec. Upload can still continue.","");};preview.onloadedmetadata=()=>{if(Number.isFinite(preview.duration))$("fileMeta").textContent=bytes(file.size)+" · "+Math.round(preview.duration/60)+" min · "+file.type;};
 status("Movie selected. It will upload directly to storage when you start.","success");updateStart();
}
$("movieFile").addEventListener("change",e=>selectFile(e.target.files[0]));
$("dropzone").addEventListener("dragover",e=>{e.preventDefault();$("dropzone").classList.add("drag");});
$("dropzone").addEventListener("dragleave",()=>$("dropzone").classList.remove("drag"));
$("dropzone").addEventListener("drop",e=>{e.preventDefault();$("dropzone").classList.remove("drag");selectFile(e.dataTransfer.files[0]);});
$("pace").addEventListener("input",e=>{$("paceValue").textContent=Number(e.target.value)===1?"Normal":Number(e.target.value)<1?"Slower":"Faster";});
function xhrPut(url,blob,contentType,onProgress,timeout=15*60*1000){
 return new Promise((resolve,reject)=>{
  const xhr=new XMLHttpRequest();
  xhr.open("PUT",url);
  xhr.withCredentials=false;
  xhr.timeout=timeout;
  if(contentType)xhr.setRequestHeader("Content-Type",contentType);
  xhr.upload.onprogress=onProgress||null;
  xhr.onload=()=>xhr.status>=200&&xhr.status<300?resolve(xhr):reject(new Error("R2 upload returned HTTP "+xhr.status+". "+String(xhr.responseText||"").slice(0,220)));
  xhr.onerror=()=>reject(new Error("Browser-to-R2 connection interrupted (status "+xhr.status+", online="+navigator.onLine+"). Check the connection or R2 browser access; completed chunks remain saved."));
  xhr.ontimeout=()=>reject(new Error("R2 upload timed out."));
  xhr.onabort=()=>reject(new Error("R2 upload was cancelled."));
  xhr.send(blob);
 });
}
async function multipartReport(data){
 return api("/api/recap/multipart/report",{method:"POST",headers:{"content-type":"application/json"},body:JSON.stringify({...data,online:navigator.onLine,userAgent:navigator.userAgent})}).catch(()=>{});
}
async function multipartUpload(file){
 const identity={name:file.name,size:file.size,lastModified:file.lastModified||0};
 const resumeKey="ahm_movies_multipart_resume_v1_"+encodeURIComponent(file.name)+"_"+file.size+"_"+identity.lastModified;
 let session=state.multipartSession;
 if(!session||session.file!==file){
  let saved=null;
  try{saved=JSON.parse(localStorage.getItem(resumeKey)||"null");}catch{}
  if(saved&&saved.file&&saved.file.name===identity.name&&saved.file.size===identity.size&&saved.file.lastModified===identity.lastModified&&saved.objectKey&&saved.uploadId&&Array.isArray(saved.parts)){
   session={...saved,file,uploadedBytes:saved.parts.reduce((sum,p)=>sum+Number(p.Size||0),0)};
   state.multipartSession=session;
   $("uploadLabel").textContent="Resuming saved upload · "+session.parts.length+" parts already uploaded";
  }else{
   const created=await api("/api/recap/multipart/create",{method:"POST",headers:{"content-type":"application/json"},body:JSON.stringify({filename:file.name,contentType:file.type,size:file.size})});
   session={file,objectKey:created.objectKey,uploadId:created.uploadId,partSize:Number(created.partSize)||5*1024*1024,parts:[],uploadedBytes:0};
   state.multipartSession=session;
   try{localStorage.setItem(resumeKey,JSON.stringify({file:identity,objectKey:session.objectKey,uploadId:session.uploadId,partSize:session.partSize,parts:session.parts,uploadedBytes:0}));}catch{}
  }
 }
 const {objectKey,uploadId,partSize,parts}=session;
 const count=Math.ceil(file.size/partSize);
 try{
  for(let partNumber=1;partNumber<=count;partNumber++){
   if(parts.some(p=>p.PartNumber===partNumber))continue;
   const begin=(partNumber-1)*partSize,end=Math.min(file.size,begin+partSize),blob=file.slice(begin,end);
   let result=null,lastError=null;
   for(let attempt=1;attempt<=10&&!result;attempt++){
    const attemptStarted=Date.now();
    try{
     await multipartReport({stage:"part-start",part:partNumber,total:count,attempt,size:blob.size});
     const signed=await api("/api/recap/multipart/part-url",{method:"POST",headers:{"content-type":"application/json"},body:JSON.stringify({objectKey,uploadId,partNumber})});
     result=await xhrPut(signed.uploadUrl,new Blob([blob],{type:""}),null,e=>{
      if(e.lengthComputable){
       const bytesDone=session.uploadedBytes+e.loaded;
       const pct=Math.round(bytesDone/file.size*100);
       $("uploadBar").style.width=pct+"%";
       $("uploadLabel").textContent="Uploading movie · part "+partNumber+"/"+count+" · "+pct+"%";
      }
     },15*60*1000);
     await multipartReport({stage:"part-success",part:partNumber,total:count,attempt,size:blob.size,elapsedMs:Date.now()-attemptStarted});
    }catch(error){
     lastError=error;
     await multipartReport({stage:"part-failed",part:partNumber,total:count,attempt,size:blob.size,elapsedMs:Date.now()-attemptStarted,message:error.message});
     if(attempt<10){
      const delay=Math.min(30000,2000*Math.pow(2,attempt-1));
      $("uploadLabel").textContent="Part "+partNumber+" interrupted · retry "+attempt+"/10 in "+Math.ceil(delay/1000)+"s · completed chunks preserved";
      await new Promise(resolve=>setTimeout(resolve,delay));
     }
    }
   }
   if(!result)throw lastError||new Error("Part "+partNumber+" failed after 6 attempts. Completed parts are saved in this upload session—tap Upload & create recap to resume.");
   const etag=result.getResponseHeader("ETag");
   if(!etag)throw new Error("R2 did not expose the ETag for upload part "+partNumber+".");
   parts.push({PartNumber:partNumber,ETag:etag,Size:blob.size});
   session.uploadedBytes+=blob.size;
   try{localStorage.setItem(resumeKey,JSON.stringify({file:identity,objectKey,uploadId,partSize,parts,uploadedBytes:session.uploadedBytes}));}catch{}
   $("uploadBar").style.width=Math.round(session.uploadedBytes/file.size*100)+"%";
   $("uploadLabel").textContent="Uploaded part "+partNumber+"/"+count+" · saved";
  }
  await api("/api/recap/multipart/complete",{method:"POST",headers:{"content-type":"application/json"},body:JSON.stringify({objectKey,uploadId,parts})});
  state.objectKey=objectKey;
  state.multipartSession=null;
  try{localStorage.removeItem(resumeKey);}catch{}
 }catch(error){
  // Keep the R2 multipart upload and completed parts alive so the next user retry
  // can resume from the first missing part instead of re-uploading the whole movie.
  throw error;
}
}
async function upload(){
 const file=state.file;
 $("uploadProgress").hidden=false;
 if(file.size>=100*1024*1024){
  $("uploadLabel").textContent="Preparing resumable secure upload…";
  await multipartUpload(file);
  $("uploadLabel").textContent="Upload complete · starting movie analysis";
  return;
 }
 const signed=await api("/api/recap/uploads",{method:"POST",headers:{"content-type":"application/json"},body:JSON.stringify({filename:file.name,contentType:file.type,size:file.size})});
 let completed=false,lastError=null;
 for(let attempt=1;attempt<=2&&!completed;attempt++){
  $("uploadBar").style.width="0%";
  $("uploadLabel").textContent=attempt===1?"Uploading movie securely…":"Connection interrupted · retrying upload (2/2)…";
  try{
   await xhrPut(signed.uploadUrl,file,file.type,e=>{
    if(e.lengthComputable){const p=Math.round(e.loaded/e.total*100);$("uploadBar").style.width=p+"%";$("uploadLabel").textContent="Uploading movie… "+p+"%";}
   },45*60*1000);
   completed=true;
  }catch(e){
   lastError=e;
   if(attempt===1&&navigator.onLine){
    $("uploadLabel").textContent="Upload interrupted · retrying once…";
    await new Promise(resolve=>setTimeout(resolve,1500));
   }
  }
 }
 if(!completed)throw lastError||new Error("Movie upload failed. Please retry.");
 state.objectKey=signed.objectKey;
 $("uploadLabel").textContent="Upload complete · starting movie analysis";
}
async function startJob(){
 if(!state.file||state.uploading||state.polling)return;
 state.uploading=true;updateStart();$("startBtn").textContent="Uploading movie…";
 try{
  status("Preparing secure upload…");await upload();
  const settings={targetMinutes:Number($("length").value),language:$("language").value,voice:$("voice").value,pace:Number($("pace").value)};
  state.recapBaseName=randomBatchCode();
  state.downloadBatchId=randomBatchCode()+"_"+Date.now().toString(36);
  const recoveryPayload={objectKey:state.objectKey,filename:state.file.name,settings};const job=await api("/api/recap/jobs",{method:"POST",headers:{"content-type":"application/json"},body:JSON.stringify(recoveryPayload)});
  state.jobId=job.id||job.job_id;try{localStorage.setItem("ahm_movies_last_job",state.jobId);localStorage.setItem("ahm_movies_recovery_payload_"+state.jobId,JSON.stringify(recoveryPayload));}catch{}state.uploading=false;state.polling=true;updateStart();
  status("Movie accepted. Full-film analysis has started.","success");$("startBtn").textContent="Recap processing…";await poll();
 }catch(e){state.uploading=false;$("startBtn").textContent="Upload & create recap →";status(e.message,"error");updateStart();}
}
async function poll(){
 if(!state.jobId)return;
 try{
  const d=await api("/api/recap/jobs/"+encodeURIComponent(state.jobId));
  const pct=Number(d.progress||0),stage=d.stage||d.status||"Processing";
  status(stage+(pct?" · "+pct+"%":""),"working");
  if(d.status==="completed"){state.polling=false;$("startBtn").textContent="Recap completed";renderEpisodes(d.episodes||[]);return;}
  if(d.status==="failed"){state.polling=false;$("startBtn").textContent="Retry recap";status(d.error||"The recap job failed.","error");updateStart();return;}
  setTimeout(poll,5000);
 }catch(e){state.polling=false;$("startBtn").textContent="Check job again";status("Could not check job status: "+e.message,"error");if(state.jobId)recoveryButton("Restart worker for uploaded movie",restartWorker);updateStart();}
}
function renderEpisodes(items){
 $("results").hidden=false;$("episodeList").innerHTML="";
 if(!items.length){$("episodeList").textContent="The worker reported completion but did not return episode files. Check worker logs.";return;}
 const downloads=[];
 items.forEach((ep,i)=>{
  const card=document.createElement("article");card.className="episode";
  const title=document.createElement("h3");title.textContent=ep.title||"Part "+(i+1);
  const meta=document.createElement("p");meta.textContent=ep.duration||"MP4 · 3:4";
  const filename=state.recapBaseName+"_"+(state.downloadBatchId||Date.now().toString(36))+"_Part_"+(i+1)+".mp4";
  const link=document.createElement("a");link.href=ep.download_url;link.textContent="Download MP4";link.className="download";link.rel="noopener";link.setAttribute("download",filename);
  link.addEventListener("click",e=>{e.preventDefault();startDownload(ep.download_url,filename);});
  downloads.push({url:ep.download_url,filename});
  card.append(title,meta,link);$("episodeList").append(card);
 });
 status("Your three-part recap is ready. Starting your MP4 downloads…","success");
 // Start the downloads automatically when the finished episodes arrive.
 // Keep the per-episode links as a fallback if the browser blocks multiple files.
 downloads.forEach((item,index)=>setTimeout(()=>startDownload(item.url,item.filename),900+index*1800));
}
function startDownload(url,filename){
 const link=document.createElement("a");link.href=url;link.download=filename;link.rel="noopener";link.style.display="none";
 document.body.appendChild(link);link.click();link.remove();
}
$("segmentFiles").addEventListener("change",e=>{
 const files=Array.from(e.target.files||[]).filter(f=>allowed.has(f.type)).sort((a,b)=>a.name.localeCompare(b.name,undefined,{numeric:true,sensitivity:"base"}));
 state.segments=files;
 $("segmentTitle").textContent=files.length?files.length+" video sections selected":"Choose split movie sections";
 $("segmentMeta").textContent=files.length?files.map(f=>f.name).join(" · ")+" | Total "+bytes(files.reduce((n,f)=>n+f.size,0)):"Select 2–24 clips; use filenames like movie_01, movie_02… to keep order";
 $("segmentStartBtn").disabled=files.length<2||files.length>24;
 $("segmentStatus").textContent=files.length<2?"Choose at least 2 sections.":files.length>24?"Maximum 24 sections.":"Sections sorted by filename. Upload proceeds one at a time.";
});
$("segmentStartBtn").addEventListener("click",async()=>{
 if(state.uploading||state.polling||state.segments.length<2)return;
 state.uploading=true;$("segmentStartBtn").disabled=true;state.multipartSession=null;
 const identities=state.segments.map(f=>({name:f.name,size:f.size,lastModified:f.lastModified||0}));
 const manifestKey="ahm_movie_segment_manifest_v1_"+identities.map(f=>encodeURIComponent(f.name)+":"+f.size+":"+f.lastModified).join("|");
 let manifest={identities,keys:[]};
 try{const saved=JSON.parse(localStorage.getItem(manifestKey)||"null");if(saved&&JSON.stringify(saved.identities)===JSON.stringify(identities)&&Array.isArray(saved.keys))manifest=saved;}catch{}
 const keys=manifest.keys;
 try{
  $("uploadProgress").hidden=false;
  for(let i=0;i<state.segments.length;i++){
   const file=state.segments[i];state.file=file;
   if(keys[i]){$("segmentStatus").textContent="Section "+(i+1)+" already uploaded · skipping";continue;}
   state.multipartSession=null;
   $("uploadLabel").textContent="Uploading section "+(i+1)+"/"+state.segments.length+" · "+file.name;
   $("segmentStatus").textContent="Uploading section "+(i+1)+" of "+state.segments.length+" ("+file.name+")";
   await multipartUpload(file);keys[i]=state.objectKey;state.objectKey=null;
   try{localStorage.setItem(manifestKey,JSON.stringify({identities,keys}));}catch{}
  }
  const settings={targetMinutes:Number($("length").value),language:$("language").value,voice:$("voice").value,pace:Number($("pace").value)};
  const cleanName=randomBatchCode();
  state.recapBaseName=cleanName;
  state.downloadBatchId=randomBatchCode()+"_"+Date.now().toString(36);
  const recoveryPayload={segmentKeys:keys,filename:cleanName,settings};const job=await api("/api/recap/jobs",{method:"POST",headers:{"content-type":"application/json"},body:JSON.stringify(recoveryPayload)});
  state.jobId=job.id||job.job_id;try{localStorage.setItem("ahm_movies_last_job",state.jobId);localStorage.setItem("ahm_movies_recovery_payload_"+state.jobId,JSON.stringify(recoveryPayload));}catch{}state.uploading=false;state.polling=true;
  try{localStorage.removeItem(manifestKey);}catch{}
  $("segmentStatus").textContent="All sections uploaded. Worker is joining them into the full movie.";
  status("Movie sections accepted. Full-film analysis has started.","success");await poll();
 }catch(err){
  state.uploading=false;$("segmentStatus").textContent="Stopped: "+err.message+" Completed uploads are retained; reselect the same sections to resume.";
  status(err.message,"error");$("segmentStartBtn").disabled=state.segments.length<2;
 }
});

$("startBtn").addEventListener("click",startJob);
$("connectionTestBtn").addEventListener("click",async()=>{
 const btn=$("connectionTestBtn"),result=$("connectionTestResult");
 btn.disabled=true;btn.textContent="Testing connection…";result.textContent="Testing multipart uploads at 32 KB, 1 MB, and 5 MB. No movie upload.";
 try{
  await browserUploadCheck();
  result.textContent="PASS: 32 KB, 1 MB, and 5 MB multipart uploads all succeeded. Your movie was not uploaded.";
  result.className="connection-test-result success";
 }catch(e){
  result.textContent="FAIL: "+e.message+" This is a small connection test only; your movie was not uploaded.";
  result.className="connection-test-result error";
 }finally{btn.disabled=false;btn.textContent="Test upload connection (small test)";}
});
checkHealth();
})();
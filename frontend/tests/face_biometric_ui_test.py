"""Browser checks for the Biometric tab's method selector and camera UI.

The REAL ``frontend/js/face-verification.js`` is loaded into a small harness
page. Only the network and the physical camera are replaced: the method API is
a stateful mock (the same response contract as Django) and getUserMedia returns
a real canvas MediaStream, or the exact DOMException a browser raises for a
missing/blocked/busy camera. No facial match is simulated here; identity and
PAD are tested server-side against the bundled ONNX models.

    python frontend/tests/face_biometric_ui_test.py

Exits non-zero on failure. Requires Python Playwright + Chromium.
"""
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

FRONTEND = Path(__file__).resolve().parents[1]

HARNESS = b"""<!doctype html>
<html><head><meta charset="utf-8"><title>Biometric UI harness</title></head>
<body>
<div id="method"></div>
<button id="open-face" type="button">Open facial verification</button>
<div id="modal-root"></div>
<script>
window.__methodState = {selected_method:'FINGERPRINT'};
window.__methodPatches = [];
window.__cameraCalls = 0;
window.__toast = [];
window.APP_CONFIG = {API_ENDPOINTS:{
  biometricMethod:'/api/admin/staff-operations/biometrics/method/',
  attendanceSettings:'/api/admin/staff-operations/attendance-settings/',
  faceEnrollment:'/api/admin/staff-operations/face/enrollment/',
  faceStaff:'/api/admin/staff-operations/face/staff/',
  faceEnrollments:'/api/admin/staff-operations/face/enrollments/',
  faceLivenessChallenge:'/api/admin/staff-operations/face/liveness/challenge/'
}};
window.Auth = {desktopHeaders:function(){return {};}};
function methodPayload(){
  return {success:true,data:{
    selected_method:window.__methodState.selected_method,
    can_set_method:true, can_configure:false, staff_id:1,
    methods:[
      {code:'FINGERPRINT',label:'Fingerprint Scanner',enabled:true,description:'DigitalPersona reader.'},
      {code:'FACE',label:'Facial Verification',enabled:true,enrolled:true,description:'Camera + server PAD.'}
    ]
  }};
}
window.API = {
  get:async function(url){
    if(url.indexOf('biometrics/method')!==-1)return methodPayload();
    if(url.indexOf('face/enrollment')!==-1)return {success:true,data:{enrolled:true,latest:{status:'ACTIVE'}}};
    return {success:true,data:{}};
  },
  patch:async function(url,body){
    window.__methodPatches.push(body);
    window.__methodState.selected_method=body.method;
    return methodPayload();
  },
  post:async function(url,body){
    if(url.indexOf('liveness/challenge')!==-1){
      return {success:true,data:{challenge_id:1,nonce:'n',challenge:'BLINK',
        instructions:'Look at the camera and blink once naturally.',
        min_frames:4,max_frames:24,min_duration_ms:700,max_duration_ms:10000,
        pad_required:true,pad_min_frames:3,pad_max_frames:8}};
    }
    return {success:true,data:{}};
  }
};
window.JONE = {esc:function(v){return String(v==null?'':v);},ui:{
  toast:function(message,tone){window.__toast.push({message:message,tone:tone});},
  modal:{
    open:function(opts){
      var root=document.getElementById('modal-root');
      root.innerHTML='';
      var wrap=document.createElement('div');
      wrap.id='modal';
      var body=document.createElement('div'); body.id='modal-body';
      var footer=document.createElement('div'); footer.id='modal-footer';
      body.appendChild(opts.body); footer.appendChild(opts.footer);
      wrap.appendChild(body); wrap.appendChild(footer); root.appendChild(wrap);
      window.__modalClose=function(){root.innerHTML='';if(opts.onClose)opts.onClose();};
    },
    close:function(){var root=document.getElementById('modal-root');root.innerHTML='';}
  }
}};
// A real MediaStream for preview tests; deterministic DOMExceptions for errors.
var canvas=document.createElement('canvas');canvas.width=640;canvas.height=480;
var ctx=canvas.getContext('2d');ctx.fillStyle='#356';ctx.fillRect(0,0,640,480);
setInterval(function(){ctx.fillStyle=Math.random()>0.5?'#356':'#365';ctx.fillRect(0,0,640,480);},100);
var cameraMode=new URLSearchParams(location.search).get('camera')||'ok';
window.__lastStream=null;
Object.defineProperty(navigator,'mediaDevices',{configurable:true,value:{getUserMedia:async function(){
  window.__cameraCalls++;
  if(cameraMode==='denied')throw new DOMException('Permission denied','NotAllowedError');
  if(cameraMode==='missing')throw new DOMException('Requested device not found','NotFoundError');
  if(cameraMode==='busy')throw new DOMException('Could not start video source','NotReadableError');
  window.__lastStream=canvas.captureStream(10);
  return window.__lastStream;
}}});
// The production module only needs the model registry/backends to finish
// booting; the actual ONNX identity/PAD checks run on the server.
window.faceapi={
  tf:{setBackend:async function(){return true;},ready:async function(){}},
  nets:{
    tinyFaceDetector:{isLoaded:true,loadFromUri:async function(){}},
    faceLandmark68Net:{isLoaded:true,loadFromUri:async function(){}},
    faceRecognitionNet:{isLoaded:true,loadFromUri:async function(){}}
  }
};
window.__openFace=function(){
  return window.JONE.faceVerification.openCaptureModal({
    title:'Facial Verification',actionLabel:'Verify & Record',
    livenessPurpose:'CLOCK',livenessAction:'CLOCK_IN'
  });
};
window.__mount=function(){
  window.__methodChanges=[];
  return window.JONE.faceVerification.mountMethodSelector(
    document.getElementById('method'),
    {onChange:function(method){window.__methodChanges.push(method);}}
  );
};
</script>
<script src="/js/face-verification.js"></script>
</body></html>"""


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _send(self, status, body, content_type):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):  # noqa: N802
        path = self.path.split("?", 1)[0]
        if path == "/":
            return self._send(200, HARNESS, "text/html; charset=utf-8")
        target = (FRONTEND / path.lstrip("/")).resolve()
        if not str(target).startswith(str(FRONTEND)) or not target.is_file():
            return self._send(404, b"not found", "text/plain")
        return self._send(200, target.read_bytes(), "application/javascript; charset=utf-8")


def main():
    from playwright.sync_api import sync_playwright

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = "http://127.0.0.1:%d" % server.server_address[1]
    ok = True
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True, args=["--no-sandbox"])
            page = browser.new_page()
            page.goto(base + "/?camera=ok", wait_until="load")

            # The selector renders both methods with the correct active state.
            page.evaluate("window.__mount()")
            page.wait_for_selector("[data-biometric-method-selector]")
            cards = page.locator("[data-method-select]")
            assert cards.count() == 2, cards.count()
            assert page.locator('[data-method-select="FINGERPRINT"]').get_attribute("aria-checked") == "true"
            assert page.locator('[data-method-select="FACE"]').get_attribute("aria-checked") == "false"
            assert "Attendance Verification Method" in page.locator("[data-biometric-method-selector]").inner_text()
            assert "Face enrolled" in page.locator('[data-method-select="FACE"]').inner_text()

            # No camera is touched until a facial action is requested.
            assert page.evaluate("window.__cameraCalls") == 0

            # Choosing Facial Verification persists to the account and updates
            # the visible active state. A fresh mount sees the server value.
            page.locator('[data-method-select="FACE"]').click()
            page.wait_for_function("window.__methodPatches.length === 1")
            assert page.evaluate("window.__methodPatches[0]") == {"method": "FACE"}
            assert page.locator('[data-method-select="FACE"]').get_attribute("aria-checked") == "true"
            page.evaluate("window.__mount()")
            page.wait_for_function(
                "document.querySelector('[data-method-select=\"FACE\"]')"
                " && document.querySelector('[data-method-select=\"FACE\"]').getAttribute('aria-checked') === 'true'"
            )
            assert page.evaluate("window.__methodChanges").count("FACE") >= 1
            print("PASS: selector labels/icons/active state and persisted account choice")

            # Opening the real capture modal requests the camera, shows the
            # live preview, then releases every track on Cancel.
            page.evaluate("window.__captureResult = null; window.__openFace().then(r => window.__captureResult = r); void 0;")
            page.wait_for_selector("[data-face-video]")
            page.wait_for_function(
                "document.querySelector('[data-face-status]')"
                " && document.querySelector('[data-face-status]').textContent.indexOf('Camera ready') !== -1"
            )
            assert page.evaluate("window.__cameraCalls") == 1
            preview = page.evaluate("""() => {
                const v=document.querySelector('[data-face-video]');
                return {hasStream:!!(v && v.srcObject), tracks:v && v.srcObject ? v.srcObject.getTracks().length : 0};
            }""")
            assert preview["hasStream"] and preview["tracks"] > 0, preview
            page.locator("#modal-footer button", has_text="Cancel").click()
            page.wait_for_function("window.__captureResult !== null")
            assert page.evaluate("window.__captureResult.cancelled") is True
            ended = page.evaluate("window.__lastStream.getTracks().every(t => t.readyState === 'ended')")
            assert ended, "camera tracks were not stopped"
            print("PASS: camera requested only on demand, preview attached, tracks released on cancel")

            # Actionable errors for blocked/missing/busy cameras.
            for mode, title, hint in [
                ("denied", "Camera permission denied", "Allow camera access"),
                ("missing", "No camera detected", "Connect a camera"),
                ("busy", "Camera is in use", "Close other camera apps"),
            ]:
                error_page = browser.new_page()
                error_page.goto(base + "/?camera=" + mode, wait_until="load")
                error_page.evaluate("window.__openFace(); void 0;")
                error_page.wait_for_selector("[data-face-status]")
                error_page.wait_for_function(
                    "document.querySelector('[data-face-status]').textContent.indexOf(%s) !== -1"
                    % json.dumps(title)
                )
                text = error_page.locator("[data-face-status]").inner_text()
                assert hint in text, (mode, text)
                assert error_page.locator("#modal-footer button", has_text="Retry Camera").is_visible()
                error_page.locator("#modal-footer button", has_text="Cancel").click()
                error_page.close()
            print("PASS: blocked, absent and busy cameras produce actionable retry guidance")

            # Leaving facial mode calls stopAllStreams, including a live stream.
            page.evaluate("window.__openFace(); void 0;")
            page.wait_for_function("window.__lastStream && window.__lastStream.getTracks().some(t => t.readyState === 'live')")
            page.evaluate("window.JONE.faceVerification.stopAllStreams()")
            assert page.evaluate("window.__lastStream.getTracks().every(t => t.readyState === 'ended')")
            print("PASS: explicit mode switch/page exit stops the webcam")
            browser.close()
    finally:
        server.shutdown()
    if not ok:
        raise SystemExit(1)


if __name__ == "__main__":
    main()

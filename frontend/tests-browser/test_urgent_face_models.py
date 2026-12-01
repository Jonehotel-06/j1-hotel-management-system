"""Real Chromium smoke test; requires `pip install playwright` and Playwright Chromium.

This uses a blank synthetic canvas, not a camera or a face. It tests bundled
model loading and mathematical inference only, not biometric enrollment.
Run: python frontend/tests-browser/test_urgent_face_models.py
"""
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
import unittest


class FaceModelBrowserSmoke(unittest.TestCase):
    def test_models_and_descriptor(self):
        from playwright.sync_api import sync_playwright
        frontend = Path(__file__).resolve().parents[1]
        handler = partial(SimpleHTTPRequestHandler, directory=str(frontend))
        server = ThreadingHTTPServer(('127.0.0.1', 0), handler)
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(headless=True, args=['--use-gl=angle', '--use-angle=swiftshader', '--enable-unsafe-swiftshader'])
                page = browser.new_page()
                page.goto(f'http://127.0.0.1:{server.server_port}/')
                page.add_script_tag(url='/js/face-verification.js')
                result = page.evaluate('''async () => {
                  await Promise.all([JONE.faceVerification.ensureModelsLoaded(), JONE.faceVerification.ensureModelsLoaded()]);
                  const canvas = document.createElement('canvas'); canvas.width=160; canvas.height=160;
                  const f=window.faceapi;
                  const faces=await f.detectAllFaces(canvas,new f.TinyFaceDetectorOptions());
                  const descriptor=await f.nets.faceRecognitionNet.computeFaceDescriptor(canvas);
                  return {backend:f.tf.getBackend(), models:[f.nets.tinyFaceDetector.isLoaded,
                    f.nets.faceLandmark68Net.isLoaded, f.nets.faceRecognitionNet.isLoaded],
                    faces:faces.length, size:descriptor.length, finite:Array.from(descriptor).every(Number.isFinite)};
                }''')
                self.assertTrue(all(result['models']), result)
                self.assertEqual(result['faces'], 0, result)
                self.assertEqual(result['size'], 128, result)
                self.assertTrue(result['finite'], result)
                print('Facial model smoke:', result)
                browser.close()
        finally:
            server.shutdown()
            server.server_close()
            thread.join()


if __name__ == '__main__':
    unittest.main()

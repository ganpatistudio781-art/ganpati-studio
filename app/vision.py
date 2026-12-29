"""OpenCV YuNet detection and SFace embeddings. No synthetic matches."""
from pathlib import Path
import cv2
import numpy as np

MODELS = Path(__file__).resolve().parent.parent / 'models'


class FaceEngine:
    def __init__(self):
        self.detector = cv2.FaceDetectorYN.create(str(MODELS / 'yunet.onnx'), '', (320, 320), 0.85, 0.3, 5000)
        self.recognizer = cv2.FaceRecognizerSF.create(str(MODELS / 'sface.onnx'), '')

    def selfie_faces(self, image):
        # Try the usual portrait scale first, then rotated views if needed.
        for turns in range(4):
            view = np.ascontiguousarray(np.rot90(image, turns))
            for side, threshold in ((960, 0.75), (640, 0.65)):
                found = self.faces(view, max_side=side, score_threshold=threshold)
                if found:
                    return found
        return []

    def faces(self, image, max_side=1600, score_threshold=0.85):
        height, width = image.shape[:2]
        scale = min(1.0, max_side / max(height, width))
        if scale < 1:
            image = cv2.resize(image, (max(1, int(width * scale)), max(1, int(height * scale))))
        height, width = image.shape[:2]
        self.detector.setScoreThreshold(score_threshold)
        self.detector.setInputSize((width, height))
        _, faces = self.detector.detect(image)
        results = []
        if faces is not None:
            for face in faces:
                aligned = self.recognizer.alignCrop(image, face)
                vector = self.recognizer.feature(aligned).reshape(-1).astype('float32')
                norm = float(np.linalg.norm(vector))
                if norm:
                    results.append(vector / norm)
        return results

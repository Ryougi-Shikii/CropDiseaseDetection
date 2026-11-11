import os
import io
import time
import base64
from typing import Optional, Dict, Any, List

from PIL import Image
import torch
from transformers import AutoImageProcessor, AutoModelForImageClassification
from fastapi import FastAPI, UploadFile, File, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
import gradio as gr

from disease_info import get_disease_info, DISEASE_DB

# ==============================================================================
# Model Loading & Configuration
# ==============================================================================
HF_MODEL_ID = "RuougiShiki/crop-disease-vit"
BASE_DIR = os.path.dirname(os.path.abspath(__file__))

# Check local weights if present, otherwise download from Hugging Face Hub
CANDIDATE_MODEL_DIRS = [
    os.path.join(BASE_DIR, 'best_vit_plant_model'),
    os.path.join(BASE_DIR, '..', 'best_vit_plant_model')
]

LOCAL_MODEL_DIR = None
for candidate in CANDIDATE_MODEL_DIRS:
    if os.path.exists(os.path.join(candidate, 'model.safetensors')):
        LOCAL_MODEL_DIR = candidate
        break

model_source = LOCAL_MODEL_DIR if LOCAL_MODEL_DIR else HF_MODEL_ID
print(f"[Engine] Loading Vision Transformer from: {model_source}")

torch.set_num_threads(min(4, os.cpu_count() or 4))
processor = AutoImageProcessor.from_pretrained(model_source)
model = AutoModelForImageClassification.from_pretrained(model_source)
model.eval()

# Warm-up pass to eliminate cold start latency
with torch.inference_mode():
    dummy = torch.zeros((1, 3, 224, 224))
    _ = model(dummy)

CLASS_NAMES = list(model.config.id2label.values()) if hasattr(model.config, 'id2label') and model.config.id2label else list(DISEASE_DB.keys())

# ==============================================================================
# Core Inference Logic
# ==============================================================================
def execute_inference(image: Image.Image) -> Dict[str, Any]:
    """Runs Vision Transformer inference and builds complete agronomic response."""
    if image.mode != "RGB":
        image = image.convert("RGB")

    # Fast bilinear downscaling if uploaded image is huge (e.g. 12-48MP smartphone photo)
    if image.width > 384 or image.height > 384:
        image.thumbnail((384, 384), Image.Resampling.BILINEAR)

    t0 = time.time()
    inputs = processor(images=image, return_tensors="pt")
    with torch.inference_mode():
        outputs = model(**inputs)
        probs = torch.nn.functional.softmax(outputs.logits, dim=-1)[0]

    top5_probs, top5_indices = torch.topk(probs, 5)
    latency_ms = round((time.time() - t0) * 1000, 1)

    best_idx = int(top5_indices[0].item())
    best_class = model.config.id2label[best_idx] if hasattr(model.config, 'id2label') and best_idx in model.config.id2label else CLASS_NAMES[best_idx]
    confidence = round(float(top5_probs[0].item() * 100.0), 2)

    top5 = []
    for prob, idx in zip(top5_probs, top5_indices):
        c_idx = int(idx.item())
        cls_name = model.config.id2label[c_idx] if hasattr(model.config, 'id2label') and c_idx in model.config.id2label else CLASS_NAMES[c_idx]
        cls_info = get_disease_info(cls_name)
        top5.append({
            "class_name": cls_name,
            "crop": cls_info['crop'],
            "condition": cls_info['condition'],
            "confidence": round(float(prob.item() * 100.0), 2),
            "is_healthy": cls_info['is_healthy']
        })

    disease_data = get_disease_info(best_class)
    is_unknown = confidence < 60.0

    return {
        "success": True,
        "predicted_class": best_class,
        "crop": disease_data['crop'],
        "condition": disease_data['condition'],
        "is_healthy": disease_data['is_healthy'],
        "confidence": confidence,
        "confidence_level": "High" if confidence >= 85 else ("Moderate" if confidence >= 65 else "Low"),
        "is_unknown": is_unknown,
        "severity": disease_data.get('severity', 'Moderate'),
        "pathogen": disease_data.get('pathogen', 'N/A'),
        "description": disease_data.get('description', ''),
        "symptoms": disease_data.get('symptoms', []),
        "organic_treatment": disease_data.get('organic_treatment', []),
        "chemical_treatment": disease_data.get('chemical_treatment', []),
        "prevention": disease_data.get('prevention', []),
        "top5": top5,
        "telemetry": {
            "latency_ms": latency_ms,
            "input_resolution": f"{image.width}x{image.height}",
            "model_architecture": "Vision Transformer (ViT-Base-Patch16-224 · 98.97% Accuracy)"
        }
    }


# ==============================================================================
# FastAPI Endpoints (Used by anni's project for fast inference)
# ==============================================================================
fastapi_app = FastAPI(title="Crop Disease ViT Inference Server")

fastapi_app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

class Base64PredictRequest(BaseModel):
    image_base64: Optional[str] = None
    sample_name: Optional[str] = None

@fastapi_app.post("/api/predict")
async def api_predict_file(file: UploadFile = File(...)):
    """Inference endpoint called when anni's project uploads a leaf image file."""
    try:
        contents = await file.read()
        image = Image.open(io.BytesIO(contents))
        return execute_inference(image)
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Inference error: {str(e)}")

@fastapi_app.post("/api/predict/json")
async def api_predict_json(req: Base64PredictRequest):
    """Inference endpoint called for base64 images or sample test cards."""
    try:
        if req.sample_name:
            examples_dir = os.path.join(BASE_DIR, 'examples')
            sample_path = os.path.join(examples_dir, os.path.basename(req.sample_name))
            if not os.path.exists(sample_path):
                raise HTTPException(status_code=404, detail="Sample image not found.")
            image = Image.open(sample_path)
            return execute_inference(image)
        elif req.image_base64:
            b64_str = req.image_base64
            if "," in b64_str:
                b64_str = b64_str.split(",", 1)[1]
            data = base64.b64decode(b64_str)
            image = Image.open(io.BytesIO(data))
            return execute_inference(image)
        else:
            raise HTTPException(status_code=400, detail="Missing image data.")
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Inference error: {str(e)}")

@fastapi_app.get("/api/samples")
async def api_samples():
    """Returns sample test images if available."""
    samples = []
    examples_dir = os.path.join(BASE_DIR, 'examples')
    if os.path.exists(examples_dir):
        for f in sorted(os.listdir(examples_dir)):
            if f.lower().endswith(('.jpg', '.jpeg', '.png')):
                samples.append({
                    "filename": f,
                    "title": f.rsplit('.', 1)[0].replace('_', ' '),
                    "url": f"/samples/{f}"
                })
    return {"samples": samples}

@fastapi_app.api_route("/api/health", methods=["GET", "HEAD"])
async def api_health():
    return {"status": "online", "model": "ViT-Base-Patch16-224", "hardware": "Hugging Face Space"}

@fastapi_app.api_route("/ping", methods=["GET", "HEAD"])
async def ping():
    return {"pong": True}


# ==============================================================================
# Gradio Web Interface (Visible directly on Hugging Face Space)
# ==============================================================================
def gradio_diagnose(img):
    if img is None:
        return "Upload an image to test.", {}, ""
    res = execute_inference(img)
    tag = "✅ Healthy Plant" if res["is_healthy"] else "🚨 Disease Detected"
    summary = f"### {tag}\n" \
              f"**Crop:** {res['crop']}  \n" \
              f"**Condition:** {res['condition']}  \n" \
              f"**Confidence:** `{res['confidence']}%`  \n" \
              f"**Inference Latency:** `{res['telemetry']['latency_ms']} ms`"

    # Confidences dictionary for gr.Label
    top_dict = {f"{item['crop']} - {item['condition']}": item["confidence"] / 100.0 for item in res["top5"]}

    # Agronomic treatment recommendations
    treatments = f"**Clinical Summary:** {res['description']}\n\n" \
                 f"**Organic Treatment:**\n" + "\n".join([f"- {o}" for o in res['organic_treatment']]) + "\n\n" \
                 f"**Chemical Treatment:**\n" + "\n".join([f"- {c}" for c in res['chemical_treatment']]) + "\n\n" \
                 f"**Prevention:**\n" + "\n".join([f"- {p}" for p in res['prevention']])

    return summary, top_dict, treatments

with gr.Blocks(title="AI Crop Disease Detector (Gradio & Fast API)") as demo:
    gr.Markdown("# 🌾 AI Crop Disease Diagnostic Engine")
    gr.Markdown("Vision Transformer (`google/vit-base-patch16-224`) with 98.97% accuracy. "
                "Provides both an interactive UI and permanent fast API (`/api/predict`) for external apps.")

    with gr.Row():
        with gr.Column():
            img_input = gr.Image(type="pil", label="Upload Crop Leaf Image")
            run_btn = gr.Button("🔍 Diagnose Leaf", variant="primary")

            examples_dir = os.path.join(BASE_DIR, "examples")
            if os.path.exists(examples_dir):
                ex_files = [os.path.join(examples_dir, f) for f in os.listdir(examples_dir) if f.lower().endswith(('.jpg', '.jpeg', '.png'))][:5]
                if ex_files:
                    gr.Examples(examples=ex_files, inputs=img_input, label="Sample Leaf Photos")

        with gr.Column():
            summary_output = gr.Markdown("Ready for leaf upload.")
            label_output = gr.Label(num_top_classes=5, label="Top 5 Predictions")
            treatments_output = gr.Markdown("Remedies & treatments will display here.")

    run_btn.click(
        fn=gradio_diagnose,
        inputs=[img_input],
        outputs=[summary_output, label_output, treatments_output],
        api_name="predict"
    )

# Mount sample images
examples_dir = os.path.join(BASE_DIR, 'examples')
if os.path.exists(examples_dir):
    fastapi_app.mount("/samples", StaticFiles(directory=examples_dir), name="samples")

# Mount Gradio app onto FastAPI
app = gr.mount_gradio_app(fastapi_app, demo, path="/")

if __name__ == "__main__":
    import uvicorn
    port = int(os.environ.get("PORT", 7860))
    uvicorn.run(app, host="0.0.0.0", port=port)

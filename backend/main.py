from fastapi import FastAPI
import torch

app = FastAPI(
    title="SiteSync AI",
    description="AI-powered Construction Monitoring Platform",
    version="1.0.0"
)


@app.get("/")
def root():
    return {
        "application": "SiteSync AI",
        "message": "Construction Monitoring API is running"
    }


@app.get("/health")
def health_check():
    return {
        "status": "healthy",
        "gpu_available": torch.cuda.is_available(),
        "gpu_name": (
            torch.cuda.get_device_name(0)
            if torch.cuda.is_available()
            else None
        )
    }
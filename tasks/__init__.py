"""
Task Registry for Storage API Celery Tasks

Loaded lazily (#7000): importing tasks.transcoding must not pull in the AI
tasks, so a worker that only transcodes needs none of their dependencies.
"""
import importlib

_WHERE = {
    'process_image_analysis': '.ai_analysis',
    'process_video_analysis': '.ai_analysis',
    'process_text_analysis': '.ai_analysis',
    'generate_embedding': '.ai_analysis',
    'process_video_transcoding': '.transcoding',
}

__all__ = list(_WHERE)


def __getattr__(name):
    if name not in _WHERE:
        raise AttributeError(f"module 'tasks' has no attribute {name!r}")
    return getattr(importlib.import_module(_WHERE[name], __name__), name)

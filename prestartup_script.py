"""Opt in to disabling pinned memory before ComfyUI initializes model management."""

import logging
import os

if os.environ.get("HORIZONTALSIGHT_DISABLE_PINNED_MEMORY") == "1":
    from comfy.cli_args import args

    args.disable_pinned_memory = True
    logging.warning("[horizontalSight] HORIZONTALSIGHT_DISABLE_PINNED_MEMORY=1, "
                    "disabled pinned memory for this ComfyUI process.")

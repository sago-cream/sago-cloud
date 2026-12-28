# MiniSago speech on Oracle

The ARM64 core image also runs Whisper on the private Compose network.
Use the same release for both containers. The image supplies the small and
Silero models, replacing the original base model configuration in PR #60.
Core waits for Whisper health. VOICEVOX uses a separate pinned ARM64 image.
Preload it on a new host before a release that skips Compose pulls.

Budget 1 CPU and 1 GiB for core and 2 CPUs and 2 GiB each for Whisper and
VOICEVOX. Neither speech endpoint should publish a host port. Verify available
capacity and model availability before rollout. Keep the existing chapter
mount and private bot environment when reconciling the host checkout.

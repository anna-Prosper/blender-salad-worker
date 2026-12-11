# blender-salad-worker

Headless Blender 5.3.0 (official Linux build, sha256-verified, Intel/AMD GPU kernels removed) plus a small
stdlib worker for SaladCloud GPU containers. The worker reads a job file from `$JOB_URL` (a scene bundle URL,
a frame list, the command and presigned upload URLs), renders the frames that are not uploaded yet, uploads each
frame as soon as it is written, and exits. The image holds no credentials and no scene data.

Built and pushed by `.github/workflows/image.yml` to `ghcr.io/anna-prosper/blender-salad-worker`.
Blender is GPL-licensed (https://www.blender.org/about/license/).

# Blender render worker for SaladCloud: Blender 5.3.0 (official Linux build, sha256-verified) + worker.py.
# No credentials, no scene data: the job file (presigned S3 URLs) arrives at run time via $JOB_URL.
# CUDA/OptiX: Blender ships its own CUDA kernels and loads OptiX from the driver, which the NVIDIA container
# runtime mounts (NVIDIA_DRIVER_CAPABILITIES=all), so no CUDA base image is needed.
ARG UBUNTU=ubuntu:24.04@sha256:168a88cc61bdd95c8f871e3903d4e0a525e340c2b28a70dadd6d1503ecc7c391

FROM ${UBUNTU} AS fetch
ARG BLENDER_VERSION=5.3.0
ARG BLENDER_SHA256=dacb8264197a3f7fda6001285a5a506fc97ee943881261c2c3bd63c882f22e05
RUN apt-get update -qq && apt-get install -y -qq --no-install-recommends curl ca-certificates xz-utils >/dev/null
RUN curl -fsSL -o /tmp/b.tar.xz https://download.blender.org/release/Blender5.3/blender-${BLENDER_VERSION}-linux-x64.tar.xz \
 && echo "${BLENDER_SHA256}  /tmp/b.tar.xz" | sha256sum -c - \
 && mkdir -p /opt/blender && tar -xJf /tmp/b.tar.xz -C /opt/blender --strip-components=1 && rm /tmp/b.tar.xz
# Strip what an NVIDIA-only renderer never loads: the AMD HIP/HIP-RT kernel binaries. (libcycles_kernel_oneapi_aot.so
# must stay: the blender binary links it directly.)
RUN du -sh /opt/blender \
 && find /opt/blender -path '*cycles/lib/*' \( -name 'kernel_gfx*' -o -name 'kernel_rt_gfx*' \) -print -delete \
 && du -sh /opt/blender

FROM ${UBUNTU}
RUN apt-get update -qq && apt-get install -y -qq --no-install-recommends ca-certificates \
      libxrender1 libxi6 libxkbcommon0 libsm6 libxxf86vm1 libxfixes3 libgl1 libegl1 libx11-6 libxext6 >/dev/null \
 && rm -rf /var/lib/apt/lists/*
COPY --from=fetch /opt/blender /opt/blender
COPY worker.py /opt/worker/worker.py
# the worker runs on Blender's own bundled Python (no system Python needed)
RUN ln -s "$(ls -d /opt/blender/*/python/bin/python3.* | head -1)" /usr/local/bin/wpython \
 && wpython -c "import ssl, json, tarfile, urllib.request; print('python ok')" \
 && /opt/blender/blender --version | head -1
ENV NVIDIA_VISIBLE_DEVICES=all NVIDIA_DRIVER_CAPABILITIES=all PYTHONUNBUFFERED=1 HOME=/root \
    SSL_CERT_FILE=/etc/ssl/certs/ca-certificates.crt
WORKDIR /root
ENTRYPOINT ["/usr/local/bin/wpython", "-u", "/opt/worker/worker.py"]

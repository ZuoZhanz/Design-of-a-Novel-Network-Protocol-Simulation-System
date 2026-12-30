FROM ubuntu:18.04

ENV DEBIAN_FRONTEND=noninteractive

# Install build dependencies for ns-3.17 (HPCC-ns3)
RUN apt-get update && apt-get install -y --no-install-recommends \
    gcc-5 \
    g++-5 \
    python \
    python-dev \
    python3 \
    python3-pip \
    make \
    pkg-config \
    libxml2-dev \
    libsqlite3-dev \
    libgsl-dev \
    libboost-dev \
    ca-certificates \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /opt/hpcc
COPY upstream/ /opt/hpcc/

# Configure and build ns-3.17 in optimized mode using gcc-5 / g++-5
WORKDIR /opt/hpcc/simulation
RUN CC=gcc-5 CXX=g++-5 ./waf configure -d optimized && \
    CC=gcc-5 CXX=g++-5 ./waf build

# Build C++ analysis utilities if possible (optional helper)
WORKDIR /opt/hpcc/analysis
RUN make || true

WORKDIR /opt/hpcc/simulation
ENTRYPOINT ["/bin/bash"]

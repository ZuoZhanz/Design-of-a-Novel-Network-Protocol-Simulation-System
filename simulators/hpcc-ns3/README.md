# 模块 1：无损网络与高精度拥塞控制仿真环境（HPCC-ns3）

本模块对应 CCF-A 顶会论文 **HPCC (ACM SIGCOMM '19)** 与 **HPCC-PINT (ACM SIGCOMM '20)** 的容器化 `ns-3` RDMA 仿真环境，支持在同一拓扑与流量负载下横向对比 **DCQCN、TIMELY、DCTCP、HPCC、HPCC-PINT** 五类典型拥塞控制协议。

## 1. 环境构建（Docker 容器化）

由于上游 `ns-3.17` 依赖 Ubuntu 18.04 与 `gcc-5/g++-5`，本项目通过 `Dockerfile` 屏蔽宿主机差异（兼容 Linux / macOS `x86_64` & `arm64`）。构建前先拉取官方开源源码至 `upstream/` 目录（该目录不提交至仓库）：

```bash
git clone https://github.com/alibaba-edu/High-Precision-Congestion-Control.git simulators/hpcc-ns3/upstream
docker build -t ai-net-sim/hpcc-ns3:latest simulators/hpcc-ns3
```

## 2. 命令行运行方式

构建完镜像后，使用统一驱动脚本 `run_experiment.py` 即可自动生成 Leaf-Spine 拓扑、流量矩阵、各协议配置文件并汇总输出标准化 `summary.json`：

```bash
# 场景 1：32 主机 100G Leaf-Spine WebSearch 混合负载（60% 负载）
python3 simulators/hpcc-ns3/run_experiment.py \
  --scenario leaf_spine \
  --protocols dcqcn,timely,dctcp,hp,hpccPint \
  --workload WebSearch_distribution.txt \
  --load 0.6 --bw 100 --duration 0.02 --buffer 32 \
  --out-dir experiments/hpcc_leaf_spine_websearch

# 场景 2：24-to-1 Incast 微突发拥塞测试
python3 simulators/hpcc-ns3/run_experiment.py \
  --scenario incast \
  --protocols dcqcn,timely,dctcp,hp,hpccPint \
  --bw 100 --buffer 32 --incast-degree 24 --incast-size 500000 \
  --out-dir experiments/hpcc_incast_24to1
```

## 3. 已验证复现结果摘要

### 3.1 场景 1：Leaf-Spine WebSearch（32 主机 · 100G · 60% 负载 · 2,743 条流）

数据文件：`experiments/hpcc_leaf_spine_websearch/summary.json`

| 协议 | Avg Slowdown | P50 | P95 | P99 | 峰值队列 MaxQ (KB) | 拥塞期均队 NZ_AvgQ (KB) | PFC Pause |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **DCQCN** | 6.773 | 4.823 | 19.712 | 30.980 | 5,424 | 557.79 | 0 |
| **TIMELY** | 5.694 | 3.337 | 18.170 | 28.656 | 7,073 | 387.58 | 0 |
| **DCTCP** | 4.007 | 3.411 | 8.593 | 17.483 | 861 | 144.89 | 0 |
| **HPCC** | 3.233 | 1.801 | 10.679 | 22.921 | **213** | **6.52** | 0 |
| **HPCC-PINT** | **2.812** | **1.756** | **8.131** | 21.839 | 244 | 10.52 | 0 |

* **核心现象**：基于交换机精确带内遥测（INT）的 `HPCC` 将拥塞期平均队列压低至 `6.52 KB`（仅为 `DCQCN` 的约 1.2%）；`HPCC-PINT` 通过将 INT 头部开销从 ~40B 压缩至 1B，进一步将平均 FCT Slowdown 降至 `2.812`。

### 3.2 场景 2：24-to-1 Incast 微突发（32 主机 · 100G · 3 轮突发共 72 条流）

数据文件：`experiments/hpcc_incast_24to1/summary.json`

| 协议 | Avg Slowdown | P95 | P99 | 峰值队列 MaxQ (KB) | 拥塞期均队 NZ_AvgQ (KB) | PFC Pause |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: |
| **DCQCN** | 19.710 | 26.513 | 26.753 | 8,697 | 2,871.53 | 0 |
| **TIMELY** | 16.196 | 20.147 | 20.175 | 9,979 | 3,408.99 | **2** |
| **DCTCP** | 19.019 | 20.345 | 20.389 | 2,092 | 511.13 | 0 |
| **HPCC** | 19.640 | 23.229 | 23.751 | 2,089 | **264.47** | **0** |
| **HPCC-PINT** | 18.762 | 22.098 | 22.786 | **2,072** | 271.47 | **0** |

* **核心现象**：在极端 24-to-1 同步微突发下，`TIMELY` 峰值队列飙升至近 `10 MB` 并触发 `2` 次链路层 PFC 暂停，而 `HPCC / HPCC-PINT` 将峰值队列稳定控制在约 `2.07 MB`、拥塞均队较 `DCQCN/TIMELY` 降低一个数量级且全程保持 **0 次 PFC**。

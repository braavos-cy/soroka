# Page models (MobileSAM Apache-2.0, SyntheticDoc MIT), the document classifier's image encoder (OpenCLIP ViT-B/32,
# MIT), the page orientation model (PP-LCNet, Apache-2.0) and the page corner model (DocAligner, Apache-2.0), as ONNX:
# the app needs onnxruntime only.
# Built once into its own image (soroka-models:<version>, see ensure.sh) because it downloads torch and the
# checkpoints (> 1 GB): as a stage of the backend build it lived only in the build cache, which Docker clears,
# and every backend build then downloaded everything again. The result image holds just /models.
FROM python:3.12-bookworm AS build
# torch on its own line: the layer is shared with any other build that installs the same (no second download)
RUN pip install --no-cache-dir torch==2.15.0 torchvision==0.29.2 --index-url https://download.pytorch.org/whl/cpu
# onnxruntime as in the app (requirements.txt): the int8 quantization is done by the version that runs it
RUN pip install --no-cache-dir timm==1.0.31 onnx==1.17.0 open_clip_torch==4.2.2 onnxruntime==1.20.1
RUN git clone https://github.com/ChaoningZhang/MobileSAM.git /src/MobileSAM \
    && git -C /src/MobileSAM checkout f706ad9c4eb7f219c00d9050e46328518ffb65d2 \
    && git clone https://github.com/tanguymagne/SyntheticDoc.git /src/SyntheticDoc \
    && git -C /src/SyntheticDoc checkout aabd9cf05f479781df432e3bd7e940f3e6716dbd \
    && pip install --no-cache-dir --no-deps -e /src/MobileSAM
RUN cd /src/SyntheticDoc/training/model \
    && curl -fsSL -o low.ckpt https://igl.ethz.ch/projects/SyntheticDoc/original_31x45.ckpt \
    && curl -fsSL -o high.ckpt https://igl.ethz.ch/projects/SyntheticDoc/highres_121x177.ckpt \
    && echo "557af82579157c000f3cbd27c79d02b2a7cfea177849dbb04b9499ff88c81b1f  low.ckpt" | sha256sum -c \
    && echo "a9b69148fb3a8bf309757106f489df17a339a03f298f59d882f5ff51ba65a91d  high.ckpt" | sha256sum -c
COPY export_models.py /src/export_models.py
RUN mkdir /models && python /src/export_models.py /models
# document / non-document image encoder (OpenCLIP ViT-B/32, MIT; weights from Hugging Face)
COPY export_docclass.py /src/export_docclass.py
RUN python /src/export_docclass.py /models
# which way is up: PP-LCNet_x1_0_doc_ori (PaddlePaddle, Apache-2.0), already ONNX: 4 classes, content turned
# 0 / 90 / 180 / 270 degrees clockwise; pinned to a revision of the Hugging Face repo and checked
RUN curl -fsSL -o /models/docorient_pplcnet.onnx \
      https://huggingface.co/PaddlePaddle/PP-LCNet_x1_0_doc_ori_onnx/resolve/7330ab7039123e46af2dc03154b9969aa412c61d/inference.onnx \
    && echo "af9a0a4f317ff0709ce752067807f819cb15d883f8ecad89f28df1c6ee2d9c92  /models/docorient_pplcnet.onnx" | sha256sum -c
# the 4 corners of a page in a photo: DocAligner, its largest model (fastvit_sa24, DocsaidLab, Apache-2.0), already
# ONNX; pinned to a revision of the Hugging Face copy and checked
RUN curl -fsSL -o /models/docaligner.onnx \
      https://huggingface.co/kittypdf/DocAligner-ONNX/resolve/b5bcc39f281246b5a62ee671bb262b82f7f00328/docaligner-fastvit-sa24.onnx \
    && echo "7f9f5a8935b2eb22b3ee0245d34996063f54562df390d34714af2d76928695bc  /models/docaligner.onnx" | sha256sum -c

FROM scratch
COPY --from=build /models /models

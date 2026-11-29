"""Export the document / non-document image encoder to ONNX (run in the models image build).

OpenCLIP ViT-B/32 (laion2b_s34b_b79k, MIT): only its image encoder, which turns a photo into a 512-number
embedding; a small logistic regression trained on such embeddings (soroka/pipeline/docclass.json) decides whether
the photo is a document. Weights quantized to int8 (89 MB instead of 351, about 3x faster on CPU; the classifier
is trained on this int8 encoder's output, so it sees what the app sees).

Input 1x3x224x224: RGB, shortest side resized to 224 (bicubic), centre crop, normalized with the CLIP mean / std.

Usage: python export_docclass.py OUT_DIR
"""
import os
import sys

import open_clip
import torch
from onnxruntime.quantization import QuantType, quantize_dynamic

out = sys.argv[1]
model, _, _ = open_clip.create_model_and_transforms("ViT-B-32", pretrained="laion2b_s34b_b79k")
model.eval()
for p in model.parameters():
    p.requires_grad_(False)
tmp = os.path.join(out, "docclass_fp32.onnx")
with torch.no_grad():
    torch.onnx.export(model.visual, torch.zeros(1, 3, 224, 224), tmp, input_names=["pixels"],
                      output_names=["embedding"], opset_version=17, dynamo=False)
# only the matrix multiplications (nearly all the weights): an int8 Conv (ConvInteger) has no CPU kernel in onnxruntime
quantize_dynamic(tmp, os.path.join(out, "docclass_int8.onnx"), weight_type=QuantType.QInt8,
                 op_types_to_quantize=["MatMul", "Gemm"])
os.remove(tmp)
print("docclass_int8.onnx", os.path.getsize(os.path.join(out, "docclass_int8.onnx")) // 2**20, "MB")

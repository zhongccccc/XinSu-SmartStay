# -*- coding: utf-8 -*-
"""把 YuNet 640 模型改成 320 输入的副本。

图内 Reshape 是 [1,-1,k]、Resize 是固定 scales（0.5 / 2.0）→ 只需改输入维；
中间 value_info 里存着 640 的旧形状，要清掉重新做 shape inference。
"""
import numpy as np
import onnx
from onnx import shape_inference

SRC = '/opt/zhikong/face/models/face_detection_yunet_2023mar.onnx'
DST = '/opt/zhikong/face/models/face_detection_yunet_2023mar_320.onnx'

m = onnx.load(SRC)
g = m.graph
inp = g.input[0]
inp.type.tensor_type.shape.dim[2].dim_value = 320
inp.type.tensor_type.shape.dim[3].dim_value = 320

# 清掉旧的中间形状，重新推断
del g.value_info[:]
m2 = shape_inference.infer_shapes(m)
print('after infer:')
for o in m2.graph.output:
    print('  ', o.name, [d.dim_value for d in o.type.tensor_type.shape.dim])

# 输出声明的维度还是 640 的（6400/1600/400）→ 按 320 改成 1600/400/100
new_counts = {8: 1600, 16: 400, 32: 100}
for o in m2.graph.output:
    stride = int(o.name.rsplit('_', 1)[-1])
    o.type.tensor_type.shape.dim[1].dim_value = new_counts[stride]
print('after patching outputs:')
for o in m2.graph.output:
    print('  ', o.name, [d.dim_value for d in o.type.tensor_type.shape.dim])

onnx.checker.check_model(m2, full_check=True)
onnx.save(m2, DST)
print('saved', DST)

import onnxruntime as ort
so = ort.SessionOptions(); so.log_severity_level = 3
s = ort.InferenceSession(DST, so, providers=['CPUExecutionProvider'])
print('inputs:', [(i.name, i.shape) for i in s.get_inputs()])
print('outputs:', [(o.name, o.shape) for o in s.get_outputs()])
x = np.random.rand(1, 3, 320, 320).astype(np.float32)
outs = s.run(None, {s.get_inputs()[0].name: x})
print('ran ok:', [o.shape for o in outs][:4])

import os
import re
import subprocess
import shutil
import time
from pathlib import Path


def auto_create_json(file_path):
    full_path = os.path.join(file_path, "IMAGES")
    json_path = os.path.join(full_path, "VbmetaDeviceInfo.deviceinfo.json")
    constant_img_path = os.path.join(full_path, "oem.img")

    pattern = r'oem.*.img'
    files = [item for item in os.listdir(full_path) if re.match(pattern, item)]
    for file in files:
        img_file = os.path.join(full_path, file)
        print(15 * "+")
        print(f"当前为{file}正在进行JSON生成, path: {img_file}")
        # 创建json文件对应的oem品牌文件夹
        oem_path = os.path.join(file_path, "singletest", file)
        os.makedirs(oem_path, exist_ok=True)
        # time.sleep(10)
        if file != "oem.img":
            os.rename(img_file, constant_img_path)
            print(f"{file}已被重命名为oem.img")
        if Path(img_file).exists():
            print(f"{file}未被正常重命名")

        subprocess.run(f"python {full_path}\\avbtool.py print_partition_digests --image {full_path}\\vbmeta.img "
                       f"--output {full_path}\\VbmetaDeviceInfo.deviceinfo.json --json")
        shutil.copy2(json_path, oem_path)
        time.sleep(0.5)
        os.remove(constant_img_path)
        os.remove(json_path)
        if os.path.exists(json_path) and os.path.exists(constant_img_path):
            print(f"{json_path} or {constant_img_path}没有被正常删除")
        else:
            print(f"{json_path} and {constant_img_path}已被删除")

        print(15 * "+")
        print(file)
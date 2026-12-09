import datetime
import os.path
import shutil
import time
import zipfile
from pathlib import Path

from DrissionPage import Chromium, ChromiumOptions

import createjson
import listenerthread

co = ChromiumOptions()
co.set_user_data_path('C:\\Users\\023617\AppData\Local\Google\Chrome\\User Data\Profile 1')
# co.set_user_data_path('C:\Users\啊实打实阿斯顿\AppData\Local\Google\Chrome\User Data')
co.set_local_port(9333)
co.set_load_mode('none')
co.set_timeouts(base=240)
# DOM树加载即停止页面加载,并设置页面加载超时时间以及retry次数
# co.set_load_mode('eager').set_timeouts(page_load=10).set_retry(times=5, interval=3)
borwser = Chromium(co)


def click_and_upload_zip(tab, file_list):
    """
    该函数用于点击并上传CTS与GTS zip文件到APA
    :param tab: 接收一个dp库下的网页标签tab
    :param file_list: 接收一个list，该list包含需要上传的zip的路径
    :return:
    """
    ele_upload = tab("xpath://div[contains(@class,'upload-area-container')]//input[@type='file' and @name='Filedata']")
    ele_upload.wait.existed(timeout=240)
    ele_upload.click.to_upload(file_list)
    ele_submit = tab("t:button@@aria-label=Submit report")
    ele_submit.wait.clickable(timeout=240)
    ele_submit.click()
    file_list.clear()


def click_and_upload_bts(tab, thread, file_list):
    """
    该函数用于在APA网页上点击并上传BTS
    :param tab: 接收一个dp库的网页标签tab
    :param thread: 接收一个线程，用于启动线程，异步检测BTS上传情况
    :param file_list: 接收一个list，该list包含需要上传的BTS包的路径
    :return:
    """
    tab.get("https://partner.android.com/firmwares/upload")
    time.sleep(5)
    input_button = tab("tag:input@@name=filefield")
    input_button.click.to_upload(file_list)
    upload_button = tab("@data-test-id=auto-submit-all-button")
    upload_button.wait.has_rect()
    upload_button.click()
    info_list = tab.eles("t:app-upload-info")
    for upload_info in info_list:
        ele_per = upload_info.ele("@class=mdc-linear-progress__bar mdc-linear-progress__primary-bar").wait.displayed()
        thread.start_listener(ele_per)

    time.sleep(5)
    file_list.clear()


def get_fingerpint():
    """
    该函数获取当天所有的OEM的fingerprint，并进行重命名
    :return:
    """
    finger_list = []
    tab = borwser.latest_tab
    tab.get('https://partner.android.com/approvals/builds?sz=100')
    oem_list = tab.eles("t:mat-row")
    for row in oem_list:
        date = row.eles("t:mat-cell")[11].text
        create_date = datetime.date.today() - datetime.date.fromisoformat(date)
        if not (int(create_date.days) >= 1):
            fingerprint = row.eles("t:mat-cell")[4].text
            fingerprint = fingerprint.replace("/", "~").replace(":", "~")
            finger_list.append([date, fingerprint])
    for i in finger_list:
        print(i[1])
    return finger_list


def create_bts(file_path, list):
    """
    该函数用于生成当天上传的所有OEM的BTS包
    :param file_path: 接收一个生成BTS路径，该路径下需要包含一个已有的BTS包
    :param list: 接收一个list，该list包含需要生成的BTS包的名字列表
    :return:
    """
    bts_path = os.path.join(file_path, "BTS")
    os.mkdir(bts_path)
    zip_path = None
    zip_name = None
    #先找到可以cp的bts包文件
    for file in os.listdir(file_path):
        if "zip" in file.title().lower():
            zip_name = file
            zip_path = os.path.join(file_path, file)
    for finger in list:
        shutil.copy(zip_path, bts_path)
        cp_zip = os.path.join(bts_path, zip_name)
        bts_zip = os.path.join(bts_path, finger[1] + ".zip")
        shutil.move(cp_zip, bts_zip)


def upload_bts2APA(file_path):
    """
    该函数用于上传BTS到APA系统，调用click_and_upload_bts方法进行上传
    :return:
    """
    file_list = []
    thread = listenerthread.ListenerTread()
    file_path = os.path.join(file_path,"BTS")
    path = Path(file_path)
    count = 0
    files = [file for file in path.iterdir()]
    remainder = len(files) % 3
    tab = borwser.latest_tab
    for file in files:
        file_list.append(file)
        if len(file_list) == 3:
            click_and_upload_bts(tab, thread, file_list) 
            count += 1
        if len(files) - (3 * count) < 3 and len(file_list) == remainder:
            click_and_upload_bts(tab, thread, file_list)


def cp_json2zip():
    """
    upload_SingleTest() 在该函数中将file_path路径下路的各个json文件复制到GTS 压缩包内，
    :return:
    """
    file_path = "D:\Android\SingleTest"
    tmp_file, tmp_json = None, None
    # 获取file_path路径下的所有文件
    path = Path(file_path)
    file_list = (item for first_level in path.iterdir()
                 if first_level.is_dir()
                 for item in first_level.iterdir())
    # 遍历文件，将json复制到GTS包内
    for file in file_list:
        if "zip" in file.name:
            tmp_file = file
        if "json" in file.name:
            tmp_json = file
            with zipfile.ZipFile(tmp_file, "a") as zipw:
                zipw.write(tmp_json, f"{tmp_file.name.removesuffix('.zip')}/device-info-files/{tmp_json.name}")



def upload_zip2APA(file_path):
    """
    该函数用于将指定路径下的GTS与CTS zip上传到APA上
    :param file_path: 需要上传到APA系统上的文件路径
    :return:
    """
    tab = borwser.latest_tab
    tab.get("https://partner.android.com/approvals/report-uploader")
    count = 0
    file_list = []
    # 遍历file_path路径下所有文件
    path = Path(file_path)
    files = (item for first_level in path.iterdir()
             if first_level.is_dir()
             for item in first_level.iterdir())
    files = list(files)
    # 计算file_path路径下所有的zip包数量
    size = len(files) / 3 * 2
    remainder = size % 8
    # 遍历所有文件，每8个一轮进行上传，num用于统计添加到当前轮数的数量，count统计总轮数
    for file in files:
        if "zip" in file.name:
            file_list.append(file)

        if len(file_list) == 8:
            count += 1
            click_and_upload_zip(tab, file_list)

        # 用于将剩下的zip压缩包上传
        if size - (8 * count) < 8 and len(file_list) == remainder:
            click_and_upload_zip(tab, file_list)


def upload_zip2APA_wp(file_path):
    """
    使用 Playwright 打开 APA Report Uploader 页面，定位上传区域并上传 zip 文件。
    当前仅负责轮询上传文件，不检查上传完成状态，也不执行提交。
    :param file_path: 需要上传到 APA 系统上的文件路径
    :return:
    """
    from playwright.sync_api import sync_playwright
    path = Path(file_path)
    files = (item for first_level in path.iterdir()
             if first_level.is_dir()
             for item in first_level.iterdir())
    zip_files = [str(file) for file in files if file.suffix.lower() == ".zip"]
    if not zip_files:
        print("未找到需要上传的 zip 文件。")
        return

    with sync_playwright() as p:
        browser = p.chromium.connect_over_cdp("http://127.0.0.1:9333")
        context = browser.contexts[0]
        page = context.pages[0] if context.pages else context.new_page()
        page.goto("https://partner.android.com/approvals/report-uploader", wait_until="domcontentloaded")
        upload_section = page.locator(
            "xpath=//div[contains(@class,'cell') and contains(@class,'half')][.//h2[normalize-space()='Report file upload']]"
        ).first
        upload_section.wait_for(state="visible", timeout=240000)

        upload_dropzone = upload_section.locator("div.xap-uploader-dropzone.upload-area").first
        upload_dropzone.wait_for(state="visible", timeout=240000)

        file_input = upload_section.locator("input[type='file'][name='Filedata']").first
        file_input.wait_for(state="attached", timeout=240000)

        for index in range(0, len(zip_files), 8):
            batch_files = zip_files[index:index + 8]
            file_input.set_input_files(batch_files)
            print(f"第 {index // 8 + 1} 批文件已加入上传队列，数量: {len(batch_files)}")
            page.wait_for_timeout(3000)


def compare_diff4zip():
    """
    该函数用于获取在upload_zip2APA()函数上传到APA系统时上传失败的oem名单
    :return:
    """
    file_path = "D:\SingleTest"
    finger_list = [finger[1].split("~")[1] for finger in get_fingerpint()]
    for file in os.listdir(file_path):
        name = file.removesuffix(".img").removeprefix("oem_")
        if name not in finger_list:
            print(name)


if __name__ == '__main__':
    #自动生成json文件
    path = "D:\Android\signed-SMARTTECH_4K_ATV5-target_files-16397043"
    # createjson.auto_create_json(path)

    # 批量生成BTS包
    # finger_list = get_fingerpint()
    # create_bts(path, finger_list)
    # upload_bts2APA(path)

    # 上传SingleTest
    cp_json2zip()
    # upload_zip2APA_wp("D:\Android\SingleTest")
    # tab = borwser.latest_tab
    # tab.get("https://partner.android.com/approvals/report-uploader")
    # click_and_upload_zip(tab, "D:\singletest\SingleTest")
    # 上传Single Test有时会因为网络问题少上传，该函数用于找出哪些是未上传的，之后手动上传
    # compare_diff4zip()

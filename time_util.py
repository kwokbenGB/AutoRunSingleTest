# --*-- conding:utf-8 --*--
# @Time : 2026/5/18 15:49
# @Author : 测试部 李嘉豪
# @Email : jhli@expressluck.com
from datetime import datetime

def get_current_time():
    current_time = datetime.now()
    formatted_time = current_time.strftime("%Y-%m-%d_%H:%M:%S")
    return formatted_time


def calculate_time_difference(start_time, end_time):
    time_format = "%Y:%m:%d_%H:%M:%S"
    start_datetime = datetime.strptime(start_time, time_format)
    end_datetime = datetime.strptime(end_time, time_format)
    time_delta = end_datetime - start_datetime
    total_seconds = time_delta.total_seconds()

    hours = total_seconds // 3600
    minutes = (total_seconds % 3600) // 60
    seconds = total_seconds % 60

    formatted_time = f"{int(hours)}H {int(minutes)}M {int(seconds)}S"
    return formatted_time



if __name__ == "__main__":
    print(get_current_time())

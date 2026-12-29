import cv2
from mineops_urls import cams

while True:
    for i, (name,source) in enumerate(cams.items(),1):
        print(i,name, 'configured' if source else 'blank')
    k = input('Camera 1-4, or Q to exit: ').strip().lower()
    if k=='q':
        break
    if k not in ('1','2','3','4'):
        continue
    name,source = list(cams.items())[int(k)-1]
    if not source:
        print('Set this camera in URLs_and_IPs.txt first.')
        continue
    cap = cv2.VideoCapture(source,cv2.CAP_FFMPEG,[cv2.CAP_PROP_OPEN_TIMEOUT_MSEC,6000,cv2.CAP_PROP_READ_TIMEOUT_MSEC,5000])
    try:
        while True:
            ok, frame = cap.read()
            if not ok:
                print('No frame. Check address, stream path and camera connection limit.')
                break
            cv2.imshow(name+' - Q to return',cv2.resize(frame,(960,540)))
            if cv2.waitKey(1)&255 in (27,81,113):
                break
    finally:
        cap.release()
        cv2.destroyAllWindows()

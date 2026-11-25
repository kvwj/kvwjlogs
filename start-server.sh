mkdir /mnt/announcements
mkdir /mnt/announcements/media
mkdir /mnt/songs
mkdir /mnt/songs/ye\ olde\ new\ gold
mkdir /mnt/songs/pls
mkdir /mnt/news
mkdir /mnt/weather
mount -t cifs //${SERVER}/${FOLDER}/Song\ Announcements -o user=${USER},pass=${PASS},uid=33,gid=33,dir_mode=0755,file_mode=0755 /mnt/announcements/media
mount -t cifs //${SERVER}/${FOLDER}/pls -o user=${USER},pass=${PASS},uid=33,gid=33,dir_mode=0755,file_mode=0755 /mnt/songs/pls
mount -t cifs //${SERVER}/${FOLDER}/ye\ olde\ new\ gold -o user=${USER},pass=${PASS},uid=33,gid=33,dir_mode=0755,file_mode=0755 /mnt/songs/ye\ olde\ new\ gold
mount -t cifs //${SERVER}/${FOLDER}/weather -o user=${USER},pass=${PASS},uid=33,gid=33,dir_mode=0755,file_mode=0755 /mnt/weather
mount -t cifs //${SERVER}/${FOLDER}/FSNNews -o user=${USER},pass=${PASS},uid=33,gid=33,dir_mode=0755,file_mode=0755 /mnt/news
cd kvwjlogs; python -m celery -A kvwjlogs.celery:app worker --loglevel=INFO &
gunicorn kvwjlogs.wsgi --user www-data --bind 0.0.0.0:8888 &
nginx -g "daemon off;"

buildings/README.txt

The configuration builds an Item for each record in "buildings-emergency.geojson". For performance, the Item uses the centroid of each record as its geometry, rather than the raw geometry.

The configuration also builds one Item for "buildings-emergency-points.csv", with point geometry read from its longitude and latitude columns.

The data was derived from FEMA's USA Structures datasets.
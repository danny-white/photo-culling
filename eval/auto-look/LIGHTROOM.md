# Lightroom Auto comparison

1. In Lightroom Classic, create a collection called **Auto comparison**. In **All Photographs**, use the Library **Text** filter set to **Filename**. Find each RAW in `photos.tsv` and add it to the collection. Match the shoot folder if a name repeats.
2. Open the collection and select the ten RAWs. Control-click the selection and choose **Create Virtual Copy**.
3. In **Develop**, work on the copies. Click **Reset** to clear earlier edits, set **White Balance** to **As Shot**, then click **Auto** in the Basic panel for each copy.
4. Export just the copies to `AICullInbox/auto-compare/` on Passport. Choose JPEG, sRGB, quality 92, and **Resize to Fit → Long Edge → 2000 pixels**. Set output sharpening to off. Use the JPEG names in the `lightroom_name` column of `photos.tsv`.
5. Tell Claude when the ten JPEGs are ready. Claude copies them into `eval/auto-look/lr/`. Open `compare.html` to see all three versions. Click any image to see it larger.

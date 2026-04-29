# Shopify Automator Pro - Vercel Serverless Architecture Plan

Aapka maujooda app **Server-based** hai (SQLite aur Background Threads use karta hai). Isse Vercel par chalane ke liye hume **Serverless-first** approach leni hogi.

Niche diye gaye steps ko follow karke aap ek naya app bana sakte hain jo Vercel par 100% stable chalega.

---

## 1. Tech Stack (The "Vercel" Way)
*   **Framework:** Next.js (App Router)
*   **Language:** TypeScript/JavaScript (Vercel par Python se zyada stable aur fast hai)
*   **Database:** Supabase (PostgreSQL) - *Free Tier Available*
*   **Background Jobs:** Upstash QStash (Queue handling) - *Free Tier Available*
*   **File Storage:** Supabase Storage (CSV uploads ke liye)
*   **Styling:** Tailwind CSS (Modern & Fast)

---

## Step 1: Database Setup (Supabase)
Vercel par SQLite nahi chal sakta, isliye hum **Supabase** use karenge.
1.  [Supabase.com](https://supabase.com/) par account banayein.
2.  Ek naya project create karein.
3.  `Tasks` aur `FailedProducts` tables banayein (SQL Editor mein):
    ```sql
    CREATE TABLE tasks (
      id UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
      filename TEXT,
      status TEXT DEFAULT 'pending',
      total_products INTEGER DEFAULT 0,
      processed_products INTEGER DEFAULT 0,
      created_at TIMESTAMP WITH TIME ZONE DEFAULT timezone('utc'::text, now())
    );
    ```

---

## Step 2: Background Sync Logic (Upstash)
Vercel 10 seconds mein function band kar deta hai. Sync job lamba chal sakta hai, isliye hum use **Queues** mein tod denge.
1.  [Upstash.com](https://upstash.com/) par QStash setup karein.
2.  Jab user CSV upload kare, toh aap ek API call karenge jo QStash ko batayega: *"Bhai, ye 100 products sync karne hain"*.
3.  QStash ek-ek karke aapke Next.js API route ko call karega (`/api/sync-single-product`).
4.  Har call sirf 1 product sync karegi (Jo 1-2 seconds mein ho jata hai), isliye Vercel kabhi crash nahi hoga.

---

## Step 3: Handling CSV Uploads
Local folder ki jagah hum **Supabase Storage** use karenge.
1.  Next.js frontend se file upload karein.
2.  File ko Supabase Bucket mein save karein.
3.  Sync job shuru karte waqt, us file ka URL fetch karein aur data read karein.

---

## Step 4: Scraping in Serverless
Yorkwall Scraper ko hume ek separate utility banana hoga.
*   Pura data ek saath scrape karne ki jagah, hum har product sync ke waqt sirf us product ka URL scrape karenge.
*   Isse memory aur time dono bachenge.

---

## Step 5: Environment Variables (Vercel Dashboard)
Vercel par `.env` file upload nahi karni hai. Dashboard mein ye keys add karein:
*   `NEXT_PUBLIC_SUPABASE_URL`
*   `NEXT_PUBLIC_SUPABASE_ANON_KEY`
*   `SHOPIFY_STORE_URL`
*   `SHOPIFY_ACCESS_TOKEN`
*   `QSTASH_TOKEN`

---

## Step-by-Step Execution Plan

### Phase 1: Project Init
1.  `npx create-next-app@latest shopify-automator-v3` run karein.
2.  Tailwind, App Router, aur TypeScript select karein.
3.  Supabase client install karein: `npm install @supabase/supabase-js`.

### Phase 2: Backend APIs
1.  `app/api/upload/route.ts`: File upload aur database entry ke liye.
2.  `app/api/qstash-handler/route.ts`: Jo QStash se triggers receive karega.
3.  `app/api/sync/route.ts`: Asli Shopify sync logic (GraphQL).

### Phase 3: Frontend Dashboard
1.  Ek modern UI banayein jo Supabase se real-time data fetch kare (using `supabase.channel`).
2.  User login ke liye Supabase Auth use karein.

---

## Conclusion
Ye architecture isliye kaam karegi kyunki isme **State (Data)** Supabase mein hai aur **Execution (Logic)** Upstash Queues mein bati hui hai. Vercel ise ek normal website ki tarah handle karega aur koi timeout error nahi dega.
